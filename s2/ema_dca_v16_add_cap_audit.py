#!/usr/bin/env python3
"""Frozen-forward control experiment for V15's DCA cap.

The entry rule is fixed to the V15 full-forward candidate.  Only the maximum
number of adverse additions changes, so this file is an audit rather than a
new parameter search.  Every variant starts flat at the 50% boundary and is
reported both for all symbols and after excluding the 30-symbol fast-screen
subset.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

import dca_signal_research as base
from ema_direction_dca_v13 import ema_gate, entry_signal
from ema_direction_dca_v12 import annotate


ROOT = Path(__file__).resolve().parent
DEFAULT_OUT = ROOT / "results_ema_dca_v16_add_cap_audit"
ENTRY = {
    "name": "w48_strict15",
    "window": 48,
    "touch": 0.005,
    "trend": "strict15",
    "confirm": False,
    "adx_min": 0.0,
    "spread_atr_min": 0.0,
}


def configs() -> list[dict[str, object]]:
    return [
        {
            "name": f"a{adds}_i3_m1.5_tp1_sl25_h72",
            "interval_pct": 0.03,
            "multiplier": 1.5,
            "max_adds": adds,
            "tp_pct": 0.01,
            "stop_pct": 0.25,
            "hold_hours": 72,
            "opposite_bars": 0,
            "exit_mode": "none",
        }
        for adds in (0, 1, 2, 3, 5)
    ]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    out = args.out if args.out.is_absolute() else (Path.cwd() / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    all_symbols = base.common_symbols()
    symbols = list(all_symbols)
    if 0 < args.limit < len(symbols):
        positions = np.linspace(0, len(symbols) - 1, args.limit, dtype=int)
        symbols = [symbols[int(position)] for position in positions]

    config_list = configs()
    names = [str(config["name"]) for config in config_list]
    trades_by_name = {name: [] for name in names}
    forward_days = 0.0
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, "5m")
        n = len(market["close"])
        start = int(n * 0.50)
        forward_days += (n - start) * base.TF_MINUTES["5m"] / 1440.0
        signal = entry_signal(market, ENTRY)
        add = ema_gate(market, "strict15")
        batch = base.simulate_symbol_batch(
            symbol,
            market,
            signal,
            config_list,
            start,
            n,
            add_signal=add,
            strict_pending_add=True,
        )
        for name in names:
            trades_by_name[name].extend(annotate(batch[name], n, name))
        if count % 25 == 0 or count == len(symbols):
            print(f"V16 add-cap forward {count}/{len(symbols)}", flush=True)

    seen_positions = np.linspace(0, len(all_symbols) - 1, 30, dtype=int)
    seen_30 = {all_symbols[int(position)] for position in seen_positions}
    clean_symbols = [symbol for symbol in symbols if symbol not in seen_30]
    clean_days = forward_days * len(clean_symbols) / max(len(symbols), 1)
    report: dict[str, object] = {
        "protocol": "fixed V15 w48 strict15 entry; TP1%; SL25%; 72h; only max_adds changes",
        "symbols_tested": len(symbols),
        "variants": {},
    }
    rows: list[dict[str, object]] = []
    for name in names:
        full = base.summarize_trades(trades_by_name[name], 0.50, 1.0)
        clean_trades = [trade for trade in trades_by_name[name] if str(trade["symbol"]) in clean_symbols]
        clean = base.summarize_trades(clean_trades, 0.50, 1.0)
        full["actual_entries_per_100_coin_day"] = 100.0 * full["trades"] / max(forward_days, 1e-12)
        clean["actual_entries_per_100_coin_day"] = 100.0 * clean["trades"] / max(clean_days, 1e-12)
        report["variants"][name] = {"all": full, "excluding_seen_30": clean}
        adds = int(next(config["max_adds"] for config in config_list if config["name"] == name))
        rows.append({
            "variant": name,
            "max_adds": adds,
            "all_trades": full["trades"],
            "all_win_rate_pct": full["win_rate_pct"],
            "all_net_pnl_usdt": full["net_pnl_usdt"],
            "all_profit_factor": full["profit_factor"],
            "all_max_drawdown_usdt": full["max_drawdown_usdt"],
            "all_max_active_notional": full["max_active_notional"],
            "all_actual_entries_per_100_coin_day": full["actual_entries_per_100_coin_day"],
            "clean_trades": clean["trades"],
            "clean_win_rate_pct": clean["win_rate_pct"],
            "clean_net_pnl_usdt": clean["net_pnl_usdt"],
            "clean_profit_factor": clean["profit_factor"],
            "clean_max_drawdown_usdt": clean["max_drawdown_usdt"],
            "clean_max_active_notional": clean["max_active_notional"],
            "clean_actual_entries_per_100_coin_day": clean["actual_entries_per_100_coin_day"],
        })

    pd.DataFrame(rows).to_csv(out / "add_cap_comparison.csv", index=False)
    pd.DataFrame([trade for trades in trades_by_name.values() for trade in trades]).to_csv(out / "forward_trades_all_variants.csv", index=False)
    (out / "ADD_CAP_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
