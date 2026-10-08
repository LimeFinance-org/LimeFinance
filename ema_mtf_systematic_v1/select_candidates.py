#!/usr/bin/env python3
"""Development-only staged candidate selection and pre-OOS freeze."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd


HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
SEED = 20260811
BOOTSTRAPS = 2000


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def wilson_lower(wins: int, trades: int, z: float = 1.959963984540054) -> float:
    if trades <= 0:
        return 0.0
    probability = wins / trades
    denominator = 1 + z * z / trades
    center = probability + z * z / (2 * trades)
    margin = z * math.sqrt(
        probability * (1 - probability) / trades + z * z / (4 * trades * trades)
    )
    return (center - margin) / denominator


def clustered_r_lower(frame: pd.DataFrame, config_id: str) -> tuple[float, float]:
    net_r = frame["net_r_sum"].to_numpy(float)
    trades = frame["trades"].to_numpy(float)
    valid = trades > 0
    net_r = net_r[valid]
    trades = trades[valid]
    if not len(trades):
        return 0.0, 0.0
    numeric = int(config_id[1:]) if config_id[1:].isdigit() else 0
    rng = np.random.default_rng(SEED + numeric)
    indices = rng.integers(0, len(trades), size=(BOOTSTRAPS, len(trades)))
    sampled_trades = trades[indices].sum(axis=1)
    sampled_r = net_r[indices].sum(axis=1)
    values = np.divide(
        sampled_r,
        sampled_trades,
        out=np.zeros_like(sampled_r),
        where=sampled_trades > 0,
    )
    return float(np.quantile(values, 0.025)), float(np.quantile(values, 0.975))


def aggregate(metrics: pd.DataFrame) -> pd.DataFrame:
    rows = []
    identity = [
        "config_id",
        "trend_tf",
        "entry_tf",
        "trend_rule",
        "entry_rule",
        "stop_pct",
        "target_pct",
    ]
    for config_id, frame in metrics.groupby("config_id", sort=True):
        first = frame.iloc[0]
        trades = int(frame["trades"].sum())
        wins = int(frame["wins"].sum())
        losses = trades - wins
        positive = float(frame["positive_net_sum_pct"].sum())
        negative = float(frame["negative_net_abs_sum_pct"].sum())
        net = float(frame["net_sum_pct"].sum())
        gross = float(frame["gross_sum_pct"].sum())
        net_r = float(frame["net_r_sum"].sum())
        average_win = positive / wins if wins else 0.0
        average_loss = negative / losses if losses else 0.0
        payoff = average_win / average_loss if average_loss else math.inf
        profit_factor = positive / negative if negative else math.inf
        fold_nets = [float(frame[f"fold{fold}_net_pct"].sum()) for fold in range(1, 5)]
        fold_trades = [int(frame[f"fold{fold}_trades"].sum()) for fold in range(1, 5)]
        lower_r, upper_r = clustered_r_lower(frame, str(config_id))
        row = {name: first[name] for name in identity}
        row.update(
            {
                "symbols": int(len(frame)),
                "symbols_with_trades": int((frame["trades"] > 0).sum()),
                "profitable_symbols": int((frame["net_sum_pct"] > 0).sum()),
                "profitable_symbol_pct": float((frame["net_sum_pct"] > 0).mean() * 100),
                "trades": trades,
                "signals_per_day_100_coins_equivalent": trades / 15.0 * (100.0 / len(frame)),
                "wins": wins,
                "losses": losses,
                "winrate_pct": wins / trades * 100 if trades else 0.0,
                "winrate_wilson_lower_pct": wilson_lower(wins, trades) * 100,
                "gross_sum_pct": gross,
                "net_sum_pct": net,
                "net_r_sum": net_r,
                "mean_net_r_per_trade": net_r / trades if trades else 0.0,
                "cluster_bootstrap_mean_r_lower": lower_r,
                "cluster_bootstrap_mean_r_upper": upper_r,
                "average_win_pct": average_win,
                "average_loss_abs_pct": average_loss,
                "payoff_ratio": payoff,
                "profit_factor": profit_factor,
                "positive_fold_count": sum(value > 0 for value in fold_nets),
                "fold1_trades": fold_trades[0],
                "fold1_net_pct": fold_nets[0],
                "fold2_trades": fold_trades[1],
                "fold2_net_pct": fold_nets[1],
                "fold3_trades": fold_trades[2],
                "fold3_net_pct": fold_nets[2],
                "fold4_trades": fold_trades[3],
                "fold4_net_pct": fold_nets[3],
                "gap_exits": int(frame["exit_gap"].sum()),
            }
        )
        rows.append(row)
    result = pd.DataFrame(rows)
    return result


def ranked(summary: pd.DataFrame, phase: str) -> pd.DataFrame:
    minimum_trades = 500 if phase == "screen" else 750
    output = summary.copy()
    output["eligible"] = (
        (output["trades"] >= minimum_trades)
        & (output["net_sum_pct"] > 0)
        & (output["profit_factor"] > 1)
        & (output["payoff_ratio"] >= 0.8)
    )
    output = output.sort_values(
        [
            "eligible",
            "winrate_wilson_lower_pct",
            "cluster_bootstrap_mean_r_lower",
            "profit_factor",
            "profitable_symbol_pct",
            "trades",
            "config_id",
        ],
        ascending=[False, False, False, False, False, False, True],
        kind="stable",
    ).reset_index(drop=True)
    output.insert(0, "development_rank", np.arange(1, len(output) + 1))
    return output


def validate_frozen_inputs() -> dict:
    audit_path = RESULTS / "data_audit.json"
    with audit_path.open(encoding="utf-8") as handle:
        audit = json.load(handle)
    checks = {
        "protocol_sha256": sha256(HERE / "PROTOCOL.md"),
        "universe_sha256": sha256(RESULTS / "universe.csv"),
        "configs_sha256": sha256(RESULTS / "configs.csv"),
        "source_artifacts_sha256": sha256(RESULTS / "source_artifacts.csv"),
    }
    for name, actual in checks.items():
        expected = audit[name]
        if actual != expected:
            raise RuntimeError(
                f"data audit {name} mismatch; rerun prepare_experiment.py: "
                f"expected={expected} actual={actual}"
            )
    return audit


def validate_metric_matrix(
    metrics: pd.DataFrame, audit: dict, phase: str, run: dict
) -> None:
    expected_symbols = (
        set(audit["screening_symbols"])
        if phase == "screen"
        else set(pd.read_csv(RESULTS / "universe.csv")["symbol"])
    )
    expected_configs = set(pd.read_csv(RESULTS / "configs.csv")["config_id"])
    expected_rows = len(expected_symbols) * len(expected_configs)
    if len(metrics) != expected_rows:
        raise RuntimeError(
            f"incomplete metric matrix: rows={len(metrics)} expected={expected_rows}"
        )
    if int(run.get("metric_rows", -1)) != expected_rows:
        raise RuntimeError("run report metric_rows does not match the required matrix")
    if set(metrics["symbol"]) != expected_symbols:
        raise RuntimeError("metric symbols do not exactly match the frozen phase universe")
    if set(metrics["config_id"]) != expected_configs:
        raise RuntimeError("metric configs do not exactly match the frozen 1000-grid")
    if metrics[["config_id", "symbol"]].duplicated().any():
        raise RuntimeError("duplicate config-symbol metric row")
    if (metrics["wins"] < 0).any() or (metrics["trades"] < metrics["wins"]).any():
        raise RuntimeError("invalid win/trade counts")


def write_selected_configs(ranking: pd.DataFrame, count: int, path: Path) -> pd.DataFrame:
    selected = ranking.head(count).copy()
    if len(selected) != count:
        raise RuntimeError(f"only {len(selected)} ranked candidates, need {count}")
    columns = [
        "config_id",
        "trend_tf",
        "entry_tf",
        "trend_rule",
        "entry_rule",
        "stop_pct",
        "target_pct",
        "development_rank",
        "eligible",
    ]
    selected[columns].to_csv(path, index=False, encoding="utf-8")
    return selected


def write_oos_cohorts(summary: pd.DataFrame, path: Path) -> pd.DataFrame:
    """Freeze two non-overlapping development-only Pareto cohorts."""
    profit = summary[
        (summary["net_sum_pct"] > 0) & (summary["profit_factor"] > 1)
    ].sort_values(
        [
            "positive_fold_count",
            "net_sum_pct",
            "profit_factor",
            "cluster_bootstrap_mean_r_lower",
            "config_id",
        ],
        ascending=[False, False, False, False, True],
        kind="stable",
    ).head(5).copy()
    if len(profit) != 5:
        raise RuntimeError(
            f"only {len(profit)} development-positive candidates, need 5"
        )
    profit.insert(0, "selection_cohort", "development_profit")
    profit.insert(1, "cohort_rank", np.arange(1, len(profit) + 1))

    frequency = summary[
        (summary["trades"] >= 750)
        & (~summary["config_id"].isin(profit["config_id"]))
    ].sort_values(
        [
            "winrate_wilson_lower_pct",
            "cluster_bootstrap_mean_r_lower",
            "profit_factor",
            "profitable_symbol_pct",
            "trades",
            "config_id",
        ],
        ascending=[False, False, False, False, False, True],
        kind="stable",
    ).head(5).copy()
    if len(frequency) != 5:
        raise RuntimeError(
            f"only {len(frequency)} non-overlapping high-frequency candidates, need 5"
        )
    frequency.insert(0, "selection_cohort", "frequency_winrate")
    frequency.insert(1, "cohort_rank", np.arange(1, len(frequency) + 1))

    selected = pd.concat([profit, frequency], ignore_index=True)
    selected.insert(0, "frozen_order", np.arange(1, len(selected) + 1))
    if len(selected) != 10 or selected["config_id"].nunique() != 10:
        raise RuntimeError("OOS freeze must contain exactly 10 unique candidates")
    columns = [
        "config_id",
        "trend_tf",
        "entry_tf",
        "trend_rule",
        "entry_rule",
        "stop_pct",
        "target_pct",
        "frozen_order",
        "selection_cohort",
        "cohort_rank",
        "development_rank",
        "eligible",
    ]
    selected[columns].to_csv(path, index=False, encoding="utf-8")
    return selected


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("screen", "dev"), required=True)
    args = parser.parse_args()
    audit = validate_frozen_inputs()
    metric_path = RESULTS / f"metrics_{args.phase}.csv"
    run_path = RESULTS / f"run_{args.phase}.json"
    with run_path.open(encoding="utf-8") as handle:
        run = json.load(handle)
    if run.get("status") != "PASS" or run.get("phase") != args.phase:
        raise RuntimeError(f"invalid run report: {run_path}")
    metrics = pd.read_csv(metric_path)
    expected_symbols = 20 if args.phase == "screen" else 100
    expected_configs = 1000
    if metrics["symbol"].nunique() != expected_symbols:
        raise RuntimeError("unexpected metric symbol count")
    if metrics["config_id"].nunique() != expected_configs:
        raise RuntimeError("unexpected metric config count")
    validate_metric_matrix(metrics, audit, args.phase, run)

    summary = ranked(aggregate(metrics), args.phase)
    summary_path = RESULTS / f"{args.phase}_summary.csv"
    summary.to_csv(summary_path, index=False, encoding="utf-8")
    if args.phase == "screen":
        selected = write_selected_configs(summary, 60, RESULTS / "screen_top60.csv")
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "phase": "screen",
                    "eligible": int(summary["eligible"].sum()),
                    "selected": len(selected),
                    "top": selected.iloc[0][
                        [
                            "config_id",
                            "trend_tf",
                            "entry_tf",
                            "trend_rule",
                            "entry_rule",
                            "stop_pct",
                            "winrate_pct",
                            "net_sum_pct",
                            "profit_factor",
                        ]
                    ].to_dict(),
                },
                ensure_ascii=False,
                allow_nan=False,
            )
        )
        return

    selected = write_oos_cohorts(summary, RESULTS / "oos_configs.csv")
    binary_path = HERE / "ema_backtest.exe"
    if not binary_path.exists():
        raise RuntimeError("ema_backtest.exe must be built before selection freeze")
    manifest = {
        "version": "ema_mtf_oos_selection_2",
        "status": "FROZEN_BEFORE_OOS",
        "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "oos_outcomes_read": False,
        "selection_uses_development_only": True,
        "candidate_count": len(selected),
        "eligible_candidate_count": int(selected["eligible"].sum()),
        "candidate_ids_in_frozen_rank_order": selected["config_id"].tolist(),
        "oos_start_inclusive_ms": audit["oos_start_inclusive_ms"],
        "oos_end_exclusive_ms": audit["study_end_exclusive_ms"],
        "oos_configs_sha256": sha256(RESULTS / "oos_configs.csv"),
        "grid_configs_sha256": sha256(RESULTS / "configs.csv"),
        "engine_sha256": sha256(HERE / "backtest.go"),
        "engine_binary_sha256": sha256(binary_path),
        "engine_tests_sha256": sha256(HERE / "backtest_test.go"),
        "selector_sha256": sha256(Path(__file__).resolve()),
        "preparer_sha256": sha256(HERE / "prepare_experiment.py"),
        "go_mod_sha256": sha256(HERE / "go.mod"),
        "protocol_sha256": sha256(HERE / "PROTOCOL.md"),
        "data_audit_sha256": sha256(RESULTS / "data_audit.json"),
        "universe_sha256": sha256(RESULTS / "universe.csv"),
        "source_artifacts_sha256": sha256(RESULTS / "source_artifacts.csv"),
        "development_metrics_sha256": sha256(metric_path),
        "development_summary_sha256": sha256(summary_path),
        "development_run_sha256": sha256(run_path),
        "screen_metrics_sha256": sha256(RESULTS / "metrics_screen.csv"),
        "screen_summary_sha256": sha256(RESULTS / "screen_summary.csv"),
        "screen_run_sha256": sha256(RESULTS / "run_screen.json"),
        "selection_rule": {
            "minimum_trades": 750,
            "requires_positive_net": True,
            "minimum_profit_factor": 1.0,
            "minimum_payoff_ratio": 0.8,
            "hard_eligibility_is_reported_not_used_to_reduce_oos_slots": True,
            "cohorts": {
                "development_profit": {
                    "count": 5,
                    "filter": ["net_sum_pct > 0", "profit_factor > 1"],
                    "lexicographic_order": [
                        "positive_fold_count desc",
                        "net_sum_pct desc",
                        "profit_factor desc",
                        "cluster_bootstrap_mean_r_lower desc",
                        "config_id asc"
                    ]
                },
                "frequency_winrate": {
                    "count": 5,
                    "filter": [
                        "trades >= 750",
                        "config_id not already selected"
                    ],
                    "lexicographic_order": [
                        "winrate_wilson_lower_pct desc",
                        "cluster_bootstrap_mean_r_lower desc",
                        "profit_factor desc",
                        "profitable_symbol_pct desc",
                        "trades desc",
                        "config_id asc"
                    ]
                }
            },
            "cluster_bootstraps": BOOTSTRAPS,
            "random_seed": SEED,
        },
        "frozen_development_metrics": selected[
            [
                "frozen_order",
                "selection_cohort",
                "cohort_rank",
                "development_rank",
                "eligible",
                "config_id",
                "trend_tf",
                "entry_tf",
                "trend_rule",
                "entry_rule",
                "stop_pct",
                "trades",
                "winrate_pct",
                "winrate_wilson_lower_pct",
                "net_sum_pct",
                "profit_factor",
                "payoff_ratio",
                "profitable_symbol_pct",
                "cluster_bootstrap_mean_r_lower",
            ]
        ].to_dict("records"),
        "real_orders_allowed": False,
    }
    atomic_json(RESULTS / "frozen_selection.json", manifest)
    print(
        json.dumps(
            {
                "status": manifest["status"],
                "eligible": int(summary["eligible"].sum()),
                "selected": len(selected),
                "primary_candidate": selected.iloc[0]["config_id"],
                "selection_manifest_sha256": sha256(
                    RESULTS / "frozen_selection.json"
                ),
            },
            ensure_ascii=False,
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
