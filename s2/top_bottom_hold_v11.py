#!/usr/bin/env python3
"""30-symbol holding-time screen for the selected channel stop."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

import dca_signal_research as base
import top_bottom_mid_v8 as channel


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_top_bottom_v11_30"
DEV = 0.50
WINDOW = 96
TOUCH = 0.005
TREND = "strict15"
CONFIRM = False
HOLD_HOURS = (3, 6, 12, 24, 48)
BUFFER = 0.01
MAX_STOP = 0.10
MIN_FAVORABLE = 0.005


def annotate(trades, n, name):
    output = base.add_trade_metadata(trades, "5m", name)
    for trade in output:
        trade["entry_phase"] = float(trade["entry_index"]) / max(n, 1)
        trade["exit_phase"] = float(trade["exit_index"]) / max(n, 1)
    return output


def stops(market):
    top, bottom, _ = channel.rolling_channel(market, WINDOW)
    close = market["close"]
    long_stop = np.maximum(bottom * (1 - BUFFER), close * (1 - MAX_STOP))
    short_stop = np.minimum(top * (1 + BUFFER), close * (1 + MAX_STOP))
    return np.where(market["15m_strict_long"], long_stop, np.where(market["15m_strict_short"], short_stop, np.nan))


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
    specs = [{"name": f"w96_t05_b1_max10_min05_hold{h}h", "hold_hours": h} for h in HOLD_HOURS]
    trades_by = {x["name"]: [] for x in specs}
    signal_count = 0
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, "5m")
        n = len(market["close"])
        dev_end = int(n * DEV)
        sig, target = channel.reversal_signal(market, WINDOW, TOUCH, TREND, CONFIRM)
        signal_count += int(np.count_nonzero(sig[int(n * 0.20):dev_end]))
        stop_levels = stops(market)
        for spec in specs:
            raw = channel.simulate(symbol, market, sig, target, MAX_STOP, MIN_FAVORABLE, 0, dev_end, stop_levels=stop_levels, hold_hours=spec["hold_hours"])
            trades_by[spec["name"]].extend(annotate(raw, n, spec["name"]))
        if count % 10 == 0 or count == len(symbols):
            print(f"top-bottom hold {count}/{len(symbols)}", flush=True)
    rows = []
    dev_days = len(symbols) * 15.0
    for spec in specs:
        trades = trades_by[spec["name"]]
        f1 = base.summarize_trades(trades, 0.20, 0.375)
        f2 = base.summarize_trades(trades, 0.375, 0.50)
        rate = 100 * signal_count / max(dev_days, 1e-12)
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
    chosen = next(x for x in specs if x["name"] == selected["name"])
    forward_trades = []
    forward_signals = 0
    correct = 0
    for symbol in symbols:
        market = base.load_market(symbol, "5m")
        n = len(market["close"])
        start = int(n * DEV)
        sig, target = channel.reversal_signal(market, WINDOW, TOUCH, TREND, CONFIRM)
        stats = base.signal_stats(sig, market["close"], start, n, base.horizon_bars("5m"))
        forward_signals += stats["signals"]
        correct += stats["correct"]
        forward_trades.extend(annotate(channel.simulate(symbol, market, sig, target, MAX_STOP, MIN_FAVORABLE, start, n, stop_levels=stops(market), hold_hours=chosen["hold_hours"]), n, chosen["name"]))
    summary = base.summarize_trades(forward_trades, 0.50, 1.0)
    summary["raw_signal_count"] = forward_signals
    summary["raw_signal_accuracy_pct"] = 100 * correct / max(forward_signals, 1)
    summary["signal_rate_per_100_per_day"] = 100 * forward_signals / max(dev_days, 1e-12)
    report = {"selected": selected.to_dict(), "forward": summary, "target_met": bool(selected.accuracy_ok and selected.positive_ok and summary["win_rate_pct"] >= 70 and summary["net_pnl_usdt"] > 0 and summary["signal_rate_per_100_per_day"] >= 50), "real_orders_allowed": False}
    pd.DataFrame(forward_trades).to_csv(out / "forward_trades.csv", index=False)
    (out / "forward_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "V11_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
