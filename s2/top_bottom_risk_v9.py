#!/usr/bin/env python3
"""Fast risk/target-distance screen for the selected top-bottom channel."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

import dca_signal_research as base
import top_bottom_mid_v8 as channel


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_top_bottom_v9_30"
WINDOW = 96
TOUCH = 0.005
TREND = "strict15"
CONFIRM = False
MIN_TARGETS = (0.003, 0.005, 0.010, 0.020)
STOPS = (0.03, 0.05, 0.10)
DEV = 0.50


def annotate(trades, n, name):
    output = base.add_trade_metadata(trades, "5m", name)
    for trade in output:
        trade["entry_phase"] = float(trade["entry_index"]) / max(n, 1)
        trade["exit_phase"] = float(trade["exit_index"]) / max(n, 1)
    return output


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
    specs = [{"name": f"w96_t05_strict_sl{s:.0%}_min{m:.1%}", "stop_pct": s, "min_favorable": m} for s in STOPS for m in MIN_TARGETS]
    trades_by = {spec["name"]: [] for spec in specs}
    signal_count_by = {spec["name"]: 0 for spec in specs}
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, "5m")
        n = len(market["close"])
        dev_end = int(n * DEV)
        sig, target = channel.reversal_signal(market, WINDOW, TOUCH, TREND, CONFIRM)
        count_signals = int(np.count_nonzero(sig[int(n * 0.20):dev_end]))
        for spec in specs:
            signal_count_by[spec["name"]] += count_signals
            raw = channel.simulate(symbol, market, sig, target, spec["stop_pct"], spec["min_favorable"], 0, dev_end)
            trades_by[spec["name"]].extend(annotate(raw, n, spec["name"]))
        if count % 10 == 0 or count == len(symbols):
            print(f"top-bottom risk {count}/{len(symbols)}", flush=True)
    rows = []
    dev_days = len(symbols) * 15.0
    for spec in specs:
        trades = trades_by[spec["name"]]
        f1 = base.summarize_trades(trades, 0.20, 0.375)
        f2 = base.summarize_trades(trades, 0.375, 0.50)
        rate = 100 * signal_count_by[spec["name"]] / max(dev_days, 1e-12)
        row = {**spec, "mean_win_rate_pct": (f1["win_rate_pct"] + f2["win_rate_pct"]) / 2, "min_win_rate_pct": min(f1["win_rate_pct"], f2["win_rate_pct"]), "mean_net_pnl_usdt": (f1["net_pnl_usdt"] + f2["net_pnl_usdt"]) / 2, "min_net_pnl_usdt": min(f1["net_pnl_usdt"], f2["net_pnl_usdt"]), "max_drawdown_usdt": max(f1["max_drawdown_usdt"], f2["max_drawdown_usdt"]), "mean_trades": (f1["trades"] + f2["trades"]) / 2, "signal_rate_per_100_per_day": rate, "frequency_ok": min(f1["trades"], f2["trades"]) >= 20, "signal_ok": rate >= 50, "accuracy_ok": min(f1["win_rate_pct"], f2["win_rate_pct"]) >= 70, "positive_ok": min(f1["net_pnl_usdt"], f2["net_pnl_usdt"]) > 0}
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
    table["selected_for_forward"] = table["name"] == selected["name"]
    table.to_csv(out / "development_candidates.csv", index=False)
    chosen = next(spec for spec in specs if spec["name"] == selected["name"])
    forward_trades = []
    signal_count = 0
    signal_correct = 0
    for symbol in symbols:
        market = base.load_market(symbol, "5m")
        n = len(market["close"])
        start = int(n * DEV)
        sig, target = channel.reversal_signal(market, WINDOW, TOUCH, TREND, CONFIRM)
        stats = base.signal_stats(sig, market["close"], start, n, base.horizon_bars("5m"))
        signal_count += stats["signals"]
        signal_correct += stats["correct"]
        forward_trades.extend(annotate(channel.simulate(symbol, market, sig, target, chosen["stop_pct"], chosen["min_favorable"], start, n), n, chosen["name"]))
    summary = base.summarize_trades(forward_trades, 0.50, 1.0)
    summary["raw_signal_count"] = signal_count
    summary["raw_signal_accuracy_pct"] = 100 * signal_correct / max(signal_count, 1)
    summary["signal_rate_per_100_per_day"] = 100 * signal_count / max(dev_days, 1e-12)
    report = {"selected": selected.to_dict(), "forward": summary, "target_met": bool(selected.accuracy_ok and selected.positive_ok and summary["win_rate_pct"] >= 70 and summary["net_pnl_usdt"] > 0 and summary["signal_rate_per_100_per_day"] >= 50), "real_orders_allowed": False}
    pd.DataFrame(forward_trades).to_csv(out / "forward_trades.csv", index=False)
    (out / "forward_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "V9_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
