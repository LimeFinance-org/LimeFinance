#!/usr/bin/env python3
"""Create the final frozen-development/OOS statistical report."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd


HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
BOOTSTRAPS = 2000
SEED = 20260811


def wilson(wins: int, trades: int) -> tuple[float, float]:
    if trades <= 0:
        return 0.0, 0.0
    z = 1.959963984540054
    p = wins / trades
    denominator = 1 + z * z / trades
    centre = p + z * z / (2 * trades)
    spread = z * math.sqrt(p * (1 - p) / trades + z * z / (4 * trades * trades))
    return (centre - spread) / denominator, (centre + spread) / denominator


def max_drawdown(values: pd.Series) -> float:
    if values.empty:
        return 0.0
    curve = values.cumsum()
    return float((curve.cummax() - curve).max())


def main() -> None:
    audit = json.loads((RESULTS / "data_audit.json").read_text(encoding="utf-8"))
    selection = pd.read_csv(RESULTS / "selection_dev_metrics.csv")
    metrics = pd.read_csv(RESULTS / "metrics_oos.csv")
    trades = pd.read_csv(RESULTS / "trades_oos.csv")
    trades["entry_dt"] = pd.to_datetime(trades["entry_time_ms"], unit="ms", utc=True)
    trades["exit_dt"] = pd.to_datetime(trades["exit_time_ms"], unit="ms", utc=True)
    trades["day"] = trades["entry_dt"].dt.strftime("%Y-%m-%d")

    all_days = pd.date_range(
        pd.to_datetime(audit["oos_start_inclusive_ms"], unit="ms", utc=True).floor("D"),
        pd.to_datetime(audit["study_end_exclusive_ms"] - 1, unit="ms", utc=True).floor("D"),
        freq="D",
    ).strftime("%Y-%m-%d")
    daily = trades.groupby(["config_id", "day"], as_index=False).agg(
        signals=("config_id", "size"), net_pct=("net_return_pct", "sum"),
    )
    configs = sorted(metrics["config_id"].unique())
    daily_rows = []
    for config_id in configs:
        base = pd.DataFrame({"config_id": config_id, "day": all_days})
        current = base.merge(daily[daily.config_id == config_id], on=["config_id", "day"], how="left").fillna({"signals": 0, "net_pct": 0.0})
        current["signals"] = current["signals"].astype(int)
        daily_rows.append(current)
    daily_full = pd.concat(daily_rows, ignore_index=True)
    daily_full.to_csv(RESULTS / "oos_daily.csv", index=False, encoding="utf-8")

    rng = np.random.default_rng(SEED)
    rows = []
    bootstrap_rows = []
    for config_id in configs:
        subset = trades[trades.config_id == config_id].sort_values(["exit_time_ms", "entry_time_ms"])
        m = metrics[metrics.config_id == config_id].sum(numeric_only=False)
        mrow = metrics[metrics.config_id == config_id].iloc[0]
        ntrades = int(subset.shape[0])
        wins = int((subset.net_return_pct > 0).sum())
        lower, upper = wilson(wins, ntrades)
        positive = subset[subset.net_return_pct > 0].net_return_pct
        negative = subset[subset.net_return_pct <= 0].net_return_pct
        symbol_frame = subset.groupby("symbol").agg(net=("net_return_pct", "sum"), trades=("net_return_pct", "size"), wins=("net_return_pct", lambda s: int((s > 0).sum())))
        symbols = symbol_frame.index.to_numpy()
        if len(symbols):
            sampled = rng.integers(0, len(symbols), size=(BOOTSTRAPS, len(symbols)))
            sampled_net = symbol_frame.net.to_numpy()[sampled].sum(axis=1)
            sampled_trades = symbol_frame.trades.to_numpy()[sampled].sum(axis=1)
            sampled_wins = symbol_frame.wins.to_numpy()[sampled].sum(axis=1)
            boot_wr = sampled_wins / np.maximum(sampled_trades, 1)
            bootstrap_rows.append({
                "config_id": config_id,
                "bootstrap_reps": BOOTSTRAPS,
                "symbol_count": len(symbols),
                "net_sum_pct_p025": float(np.quantile(sampled_net, 0.025)),
                "net_sum_pct_median": float(np.quantile(sampled_net, 0.5)),
                "net_sum_pct_p975": float(np.quantile(sampled_net, 0.975)),
                "win_rate_p025": float(np.quantile(boot_wr, 0.025)),
                "win_rate_median": float(np.quantile(boot_wr, 0.5)),
                "win_rate_p975": float(np.quantile(boot_wr, 0.975)),
            })
        current_daily = daily_full[daily_full.config_id == config_id].signals
        rows.append({
            "config_id": config_id,
            "trend_tf": mrow.trend_tf,
            "entry_tf": mrow.entry_tf,
            "trend_rule": mrow.trend_rule,
            "family": mrow.family,
            "variant": int(mrow.variant),
            "stop_target_pct": 100 * float(mrow.stop_pct),
            "exit_mode": mrow.exit_mode,
            "oos_trades": ntrades,
            "oos_wins": wins,
            "oos_win_rate_pct": 100 * wins / ntrades if ntrades else 0.0,
            "oos_wilson_lower_pct": 100 * lower,
            "oos_wilson_upper_pct": 100 * upper,
            "oos_signals_per_day_mean": float(current_daily.mean()),
            "oos_signals_per_day_min": int(current_daily.min()),
            "oos_signals_per_day_max": int(current_daily.max()),
            "oos_days_ge_50_signals": int((current_daily >= 50).sum()),
            "oos_gross_sum_pct": float(subset.gross_return_pct.sum()),
            "oos_execution_sum_pct": float(subset.execution_return_pct.sum()),
            "oos_fees_pct": float(subset.fees_pct.sum()),
            "oos_net_sum_pct": float(subset.net_return_pct.sum()),
            "oos_profit_factor": float(positive.sum() / abs(negative.sum())) if not negative.empty and negative.sum() != 0 else float("nan"),
            "oos_avg_winner_net_pct": float(positive.mean()) if not positive.empty else 0.0,
            "oos_avg_loser_net_pct": float(negative.mean()) if not negative.empty else 0.0,
            "oos_gross_payoff_ratio": float(subset[subset.gross_return_pct > 0].gross_return_pct.mean() / abs(subset[subset.gross_return_pct <= 0].gross_return_pct.mean())) if (subset.gross_return_pct > 0).any() and (subset.gross_return_pct <= 0).any() else float("nan"),
            "oos_max_drawdown_pct_points": max_drawdown(subset.net_return_pct),
            "oos_exit_target": int(subset.exit_reason.eq("target").sum()),
            "oos_exit_stop": int(subset.exit_reason.eq("stop").sum()),
            "oos_exit_timeout": int(subset.exit_reason.eq("timeout").sum()),
            "oos_exit_phase_end": int(subset.exit_reason.eq("phase_end").sum()),
        })

    summary = pd.DataFrame(rows).merge(
        selection[["config_id", "trades", "wins", "net_sum_pct", "win_rate", "trades_per_day", "min_fold_net_pct", "all_three_folds_positive"]].rename(columns={
            "trades": "dev_trades", "wins": "dev_wins", "net_sum_pct": "dev_net_sum_pct", "win_rate": "dev_win_rate", "trades_per_day": "dev_signals_per_day",
        }),
        on="config_id", how="left", validate="one_to_one",
    )
    boot = pd.DataFrame(bootstrap_rows)
    summary = summary.merge(boot, on="config_id", how="left", validate="one_to_one")
    # The user's wording is a daily minimum, so keep the mean diagnostic but
    # use the minimum OOS day for the strict acceptance gate.
    summary["pass_frequency"] = summary["oos_signals_per_day_mean"] >= 50
    summary["pass_frequency_all_days"] = summary["oos_signals_per_day_min"] >= 50
    summary["pass_win_rate"] = summary["oos_win_rate_pct"] >= 70
    summary["pass_net_positive"] = summary["oos_net_sum_pct"] > 0
    summary["pass_net"] = summary["oos_net_sum_pct"] >= 100
    summary["pass_all_targets"] = summary[["pass_frequency_all_days", "pass_win_rate", "pass_net"]].all(axis=1)
    summary = summary.sort_values("oos_net_sum_pct", ascending=False)
    summary.to_csv(RESULTS / "oos_summary.csv", index=False, encoding="utf-8")
    boot.to_csv(RESULTS / "oos_symbol_bootstrap.csv", index=False, encoding="utf-8")

    dev_max_wr = 100 * float(summary["dev_win_rate"].max())
    oos_max_wr = float(summary["oos_win_rate_pct"].max())
    dev_max_net = float(summary["dev_net_sum_pct"].max())
    oos_max_net = float(summary["oos_net_sum_pct"].max())
    oos_max_frequency = float(summary["oos_signals_per_day_mean"].max())

    lines = [
        "# EMA MTF systematic v2 final report",
        "",
        "Status: **FAIL target acceptance**. This is an honest frozen OOS result; no OOS result was used to change code or parameters.",
        "",
        f"Study: {audit['study_start_utc']} through {audit['study_end_utc']}; development/OOS split: {audit['split_utc']}. Universe: {audit['universe_size']} symbols. OOS candidates: {len(configs)}.",
        "",
        "## Acceptance",
        "",
        f"- Candidates with OOS net > 0: {int(summary.pass_net_positive.sum())}/{len(summary)}.",
        f"- Candidates with OOS net >= 100 percentage points: {int(summary.pass_net.sum())}/{len(summary)}.",
        f"- Candidates with OOS mean >= 50 signals/day: {int(summary.pass_frequency.sum())}/{len(summary)}.",
        f"- Candidates with OOS minimum on every day >= 50 signals: {int(summary.pass_frequency_all_days.sum())}/{len(summary)}.",
        f"- Candidates with OOS win rate >= 70%: {int(summary.pass_win_rate.sum())}/{len(summary)}.",
        f"- Candidates passing all three: {int(summary.pass_all_targets.sum())}/{len(summary)}.",
        "- Returns are summed per trade in percentage points, with 5 bp taker fee and 1 bp slippage per side; they are not a capital-constrained portfolio equity curve.",
        "",
        "## OOS candidate table",
        "",
        "| ID | Architecture/family | Risk | Trades/day mean (min) | Win rate (Wilson 95%) | Net % points | PF | Max DD | All targets |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for _, row in summary.iterrows():
        lines.append(
            f"| {row.config_id} | {row.trend_tf}->{row.entry_tf} {row.trend_rule}/{row.family} | {row.stop_target_pct:.0f}% | {row.oos_signals_per_day_mean:.1f} ({row.oos_signals_per_day_min}) | {row.oos_win_rate_pct:.1f}% ({row.oos_wilson_lower_pct:.1f}-{row.oos_wilson_upper_pct:.1f}) | {row.oos_net_sum_pct:.1f} | {row.oos_profit_factor:.2f} | {row.oos_max_drawdown_pct_points:.1f} | {'PASS' if row.pass_all_targets else 'FAIL'} |"
        )
    lines.extend([
        "",
        "## Interpretation",
        "",
        f"The development candidates had a maximum win rate of {dev_max_wr:.1f}% and maximum net sum of {dev_max_net:.1f} percentage points. In the frozen OOS, the maximum win rate was {oos_max_wr:.1f}% and maximum net sum was {oos_max_net:.1f} percentage points; the highest OOS frequency was {oos_max_frequency:.1f} signals/day. No candidate met the 70% win-rate target, and the positive OOS candidates did not reach 100 percentage points of net return.",
        "",
        "The result is consistent with development-set selection/market-regime overfitting rather than a safe live edge. The engine itself uses next-bar execution, completed higher-timeframe closes, linear long/short returns, realistic fee/slippage, gap handling, and one net position per symbol/configuration; passing the code tests does not make the strategy profitable.",
        "",
        "Generated artifacts: `oos_summary.csv`, `oos_daily.csv`, `oos_symbol_bootstrap.csv`, and `trades_oos.csv`.",
    ])
    (RESULTS / "FINAL_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    acceptance = {
        "status": "FAIL",
        "candidate_count": len(summary),
        "oos_positive_net_candidates": int(summary.pass_net_positive.sum()),
        "oos_net_ge_100_candidates": int(summary.pass_net.sum()),
        "oos_frequency_pass_candidates": int(summary.pass_frequency.sum()),
        "oos_frequency_all_days_pass_candidates": int(summary.pass_frequency_all_days.sum()),
        "oos_win_rate_pass_candidates": int(summary.pass_win_rate.sum()),
        "oos_all_targets_pass_candidates": int(summary.pass_all_targets.sum()),
        "real_orders_allowed": False,
        "final_report": str(RESULTS / "FINAL_REPORT.md"),
    }
    (RESULTS / "acceptance.json").write_text(json.dumps(acceptance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(acceptance, ensure_ascii=False))


if __name__ == "__main__":
    main()
