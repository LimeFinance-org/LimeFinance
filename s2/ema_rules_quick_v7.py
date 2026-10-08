#!/usr/bin/env python3
"""Fast 30-symbol benchmark of fixed EMA multi-timeframe rules."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import dca_signal_research as base
import path_outcome_dca as prior


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_ema_rules_v7_30"
EXEC_TF = "5m"
DEV = 0.50

RULES = tuple(base.RULE_SPECS)
DCA_CONFIGS: tuple[dict[str, Any], ...] = (
    {"name": "noadd_tp1_sl5", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.05, "hold_hours": 48, "opposite_bars": 2},
    {"name": "noadd_tp3_sl5", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.05, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a1_i3_tp3_sl5", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 1, "tp_pct": 0.03, "stop_pct": 0.05, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a3_i3_m1.2_tp3_sl10", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 3, "tp_pct": 0.03, "stop_pct": 0.10, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a3_i4_m1.5_tp5_sl15", "interval_pct": 0.04, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.05, "stop_pct": 0.15, "hold_hours": 48, "opposite_bars": 2},
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    out = args.out if args.out.is_absolute() else (Path.cwd() / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    symbols = base.common_symbols()
    if 0 < args.limit < len(symbols):
        positions = np.linspace(0, len(symbols) - 1, args.limit, dtype=int)
        symbols = [symbols[int(p)] for p in positions]
    names = [f"{rule['name']}_{cfg['name']}" for rule in RULES for cfg in DCA_CONFIGS]
    trades_by_name = {name: [] for name in names}
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        dev_end = int(n * DEV)
        entry_cols = []
        configs = []
        for rule in RULES:
            sig = base.rule_signal(market, rule)
            for cfg in DCA_CONFIGS:
                name = f"{rule['name']}_{cfg['name']}"
                entry_cols.append(sig)
                item = dict(cfg)
                item["name"] = name
                configs.append(item)
        matrix = np.column_stack(entry_cols)
        batch = base.simulate_symbol_batch(symbol, market, matrix, configs, 0, dev_end, add_signal=matrix, strict_pending_add=True)
        for name in names:
            trades_by_name[name].extend(prior.annotate(batch[name], n, name))
        if count % 10 == 0 or count == len(symbols):
            print(f"ema rules {count}/{len(symbols)}", flush=True)

    rows = []
    signal_denominator_days = len(symbols) * 15.0
    for rule in RULES:
        for cfg in DCA_CONFIGS:
            name = f"{rule['name']}_{cfg['name']}"
            trades = trades_by_name[name]
            f1 = base.summarize_trades(trades, 0.20, 0.375)
            f2 = base.summarize_trades(trades, 0.375, 0.50)
            signal_count = 0
            for symbol in symbols:
                market = base.load_market(symbol, EXEC_TF)
                sig = base.rule_signal(market, rule)
                signal_count += int(np.count_nonzero(sig[int(len(sig) * 0.20):int(len(sig) * 0.50)]))
            row = {
                "candidate": name, "rule": rule["name"], **{f"dca_{k}": v for k, v in cfg.items()},
                "mean_win_rate_pct": (f1["win_rate_pct"] + f2["win_rate_pct"]) / 2,
                "min_win_rate_pct": min(f1["win_rate_pct"], f2["win_rate_pct"]),
                "mean_net_pnl_usdt": (f1["net_pnl_usdt"] + f2["net_pnl_usdt"]) / 2,
                "min_net_pnl_usdt": min(f1["net_pnl_usdt"], f2["net_pnl_usdt"]),
                "max_drawdown_usdt": max(f1["max_drawdown_usdt"], f2["max_drawdown_usdt"]),
                "mean_trades": (f1["trades"] + f2["trades"]) / 2,
                "mean_adds": (f1["avg_adds"] + f2["avg_adds"]) / 2,
                "max_adds_observed": max(f1["max_adds"], f2["max_adds"]),
                "signal_rate_per_100_per_day": 100 * signal_count / max(signal_denominator_days, 1e-12),
                "frequency_ok": min(f1["trades"], f2["trades"]) >= 20,
                "signal_ok": 100 * signal_count / max(signal_denominator_days, 1e-12) >= 50,
                "accuracy_ok": min(f1["win_rate_pct"], f2["win_rate_pct"]) >= 70,
                "positive_ok": min(f1["net_pnl_usdt"], f2["net_pnl_usdt"]) > 0,
            }
            row["robust_score"] = row["min_net_pnl_usdt"] - 0.25 * row["max_drawdown_usdt"] + 0.02 * (row["min_win_rate_pct"] - 70)
            rows.append(row)
    table = pd.DataFrame(rows)
    eligible = table[table.frequency_ok & table.signal_ok]
    feasible = eligible[eligible.accuracy_ok & eligible.positive_ok]
    if feasible.empty:
        feasible = eligible[eligible.positive_ok]
    if feasible.empty:
        feasible = eligible if not eligible.empty else table
    selected = feasible.sort_values(["robust_score", "min_net_pnl_usdt", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    table["selected_for_forward"] = table.candidate == selected.candidate
    table.to_csv(out / "development_candidates.csv", index=False)

    rule = next(item for item in RULES if item["name"] == selected.rule)
    cfg = next(item for item in DCA_CONFIGS if item["name"] == selected.dca_name)
    forward_trades = []
    signal_count = 0
    signal_correct = 0
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        start = int(n * DEV)
        sig = base.rule_signal(market, rule)
        stats = base.signal_stats(sig, market["close"], start, n, base.horizon_bars(EXEC_TF))
        signal_count += stats["signals"]
        signal_correct += stats["correct"]
        batch = base.simulate_symbol_batch(symbol, market, sig, [cfg], start, n, add_signal=sig, strict_pending_add=True)
        forward_trades.extend(prior.annotate(batch[cfg["name"]], n, str(selected.candidate)))
    summary = base.summarize_trades(forward_trades, 0.50, 1.0)
    summary["raw_signal_count"] = signal_count
    summary["raw_signal_accuracy_pct"] = 100 * signal_correct / max(signal_count, 1)
    summary["signal_rate_per_100_per_day"] = 100 * signal_count / max(signal_denominator_days, 1e-12)
    report = {"selected": selected.to_dict(), "forward": summary, "target_met": bool(selected.accuracy_ok and selected.positive_ok and summary["win_rate_pct"] >= 70 and summary["net_pnl_usdt"] > 0 and summary["signal_rate_per_100_per_day"] >= 50), "real_orders_allowed": False}
    pd.DataFrame(forward_trades).to_csv(out / "forward_trades.csv", index=False)
    (out / "forward_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "V7_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
