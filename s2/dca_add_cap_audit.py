#!/usr/bin/env python3
"""Frozen-forward audit of the maximum DCA add count.

The entry and macro regime are fixed.  Every variant starts flat exactly at
the 50% boundary, so no development position can affect forward entries.
Only max_adds changes; this is a control experiment, not parameter fitting.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

import dca_signal_research as base
from ema_direction_dca_v13 import entry_signal, ema_gate
from ema_direction_dca_v12 import annotate


ROOT = Path(__file__).resolve().parent
DEFAULT_OUT = ROOT / "results_ema_dca_v14_add_cap_audit"
ENTRY = {
    "name": "w96_relaxed15_spread25",
    "window": 96,
    "touch": 0.005,
    "trend": "relaxed15",
    "confirm": False,
    "adx_min": 0.0,
    "spread_atr_min": 0.25,
}


def configs() -> list[dict[str, object]]:
    return [
        {
            "name": f"a{adds}_i3_m1.5_tp1_sl20_h72_noexit",
            "interval_pct": 0.03,
            "multiplier": 1.5,
            "max_adds": adds,
            "tp_pct": 0.01,
            "stop_pct": 0.20,
            "hold_hours": 72,
            "opposite_bars": 0,
        }
        for adds in (0, 1, 2, 3, 5)
    ]


def summary(trades: list[dict[str, object]], phase_start: float, phase_end: float, days: float) -> dict[str, object]:
    result = base.summarize_trades(trades, phase_start, phase_end)
    result["actual_entries_per_100_coin_day"] = 100.0 * float(result["trades"]) / max(days, 1e-12)
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    out = args.out if args.out.is_absolute() else (Path.cwd() / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    symbols = base.common_symbols()
    if 0 < args.limit < len(symbols):
        positions = np.linspace(0, len(symbols) - 1, args.limit, dtype=int)
        symbols = [symbols[int(position)] for position in positions]
    configs_list = configs()
    names = [str(config["name"]) for config in configs_list]
    trades_by_name = {name: [] for name in names}
    seen_30_positions = np.linspace(0, len(base.common_symbols()) - 1, 30, dtype=int)
    seen_30 = {base.common_symbols()[int(position)] for position in seen_30_positions}
    forward_days = 0.0

    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, "5m")
        n = len(market["close"])
        start = int(n * 0.50)
        forward_days += (n - start) * base.TF_MINUTES["5m"] / 1440.0
        signal = entry_signal(market, ENTRY)
        add = ema_gate(market, "relaxed15")
        batch = base.simulate_symbol_batch(
            symbol,
            market,
            signal,
            configs_list,
            start,
            n,
            add_signal=add,
            strict_pending_add=True,
        )
        for name in names:
            trades_by_name[name].extend(annotate(batch[name], n, name))
        if count % 25 == 0 or count == len(symbols):
            print(f"DCA add-cap forward {count}/{len(symbols)}", flush=True)

    rows: list[dict[str, object]] = []
    report: dict[str, object] = {
        "protocol": "fixed w96 relaxed15 EMA/ATR>=0.25 entry; frozen forward starts flat at 50%; only max_adds changes",
        "symbols_tested": len(symbols),
        "variants": {},
    }
    for name in names:
        all_trades = trades_by_name[name]
        unseen_trades = [trade for trade in all_trades if str(trade["symbol"]) not in seen_30]
        full = summary(all_trades, 0.50, 1.0, forward_days)
        unseen_days = forward_days * (len(symbols) - len(seen_30.intersection(symbols))) / max(len(symbols), 1)
        unseen = summary(unseen_trades, 0.50, 1.0, unseen_days)
        report["variants"][name] = {"all_487_or_limit": full, "excluding_seen_30": unseen}
        rows.append({
            "variant": name,
            "max_adds": int(next(config["max_adds"] for config in configs_list if config["name"] == name)),
            "all_trades": full["trades"],
            "all_win_rate_pct": full["win_rate_pct"],
            "all_net_pnl_usdt": full["net_pnl_usdt"],
            "all_profit_factor": full["profit_factor"],
            "all_max_drawdown_usdt": full["max_drawdown_usdt"],
            "all_avg_adds": full["avg_adds"],
            "all_actual_entries_per_100_coin_day": full["actual_entries_per_100_coin_day"],
            "unseen_trades": unseen["trades"],
            "unseen_win_rate_pct": unseen["win_rate_pct"],
            "unseen_net_pnl_usdt": unseen["net_pnl_usdt"],
            "unseen_profit_factor": unseen["profit_factor"],
            "unseen_max_drawdown_usdt": unseen["max_drawdown_usdt"],
            "unseen_avg_adds": unseen["avg_adds"],
            "unseen_actual_entries_per_100_coin_day": unseen["actual_entries_per_100_coin_day"],
        })
    pd.DataFrame(rows).to_csv(out / "add_cap_comparison.csv", index=False)
    pd.DataFrame([trade for trades in trades_by_name.values() for trade in trades]).to_csv(out / "forward_trades_all_variants.csv", index=False)
    (out / "ADD_CAP_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
