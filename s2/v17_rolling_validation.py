#!/usr/bin/env python3
"""Rolling validation for the frozen V17 candidate.

This is a post-selection robustness check, not a new search.  The candidate
and execution rules are fixed to the full-development selection.  Each
symbol is evaluated on three non-overlapping forward windows inside the
second half (50%-66.67%, 66.67%-83.33%, 83.33%-100%), with no parameter
changes between windows.  Trades are kept separate per window so positions
cannot leak across a boundary.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import dca_signal_research as base
from ema_direction_dca_v13 import ema_gate, entry_signal
from ema_direction_dca_v12 import annotate


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_ema_dca_v17_rolling"
ENTRY = {
    "name": "w48_strict15",
    "window": 48,
    "touch": 0.005,
    "trend": "strict15",
    "confirm": False,
    "adx_min": 0.0,
    "spread_atr_min": 0.0,
}
CONFIG = {
    "name": "w48_strict15_a0_tp1_sl25_h96",
    "interval_pct": 0.03,
    "multiplier": 1.5,
    "max_adds": 0,
    "tp_pct": 0.01,
    "stop_pct": 0.25,
    "hold_hours": 96,
    "opposite_bars": 0,
    "exit_mode": "none",
}


def main() -> None:
    symbols = base.common_symbols()
    parts: list[dict[str, object]] = []
    trades_all: list[dict[str, object]] = []
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, "5m")
        n = len(market["close"])
        signal = entry_signal(market, ENTRY)
        add = ema_gate(market, "strict15")
        for window_no, (fraction_start, fraction_end) in enumerate(((0.50, 2.0 / 3.0), (2.0 / 3.0, 5.0 / 6.0), (5.0 / 6.0, 1.0)), start=1):
            start = int(n * fraction_start)
            end = int(n * fraction_end)
            batch = base.simulate_symbol_batch(
                symbol,
                market,
                signal,
                [CONFIG],
                start,
                end,
                add_signal=add,
                strict_pending_add=True,
            )
            trades = annotate(batch[CONFIG["name"]], n, f"{CONFIG['name']}_window{window_no}")
            summary = base.summarize_trades(trades, fraction_start, fraction_end)
            summary.update({"window": window_no, "fraction_start": fraction_start, "fraction_end": fraction_end, "symbol": symbol})
            parts.append(summary)
            trades_all.extend(trades)
        if count % 25 == 0 or count == len(symbols):
            print(f"V17 rolling validation {count}/{len(symbols)}", flush=True)

    table = pd.DataFrame(parts)
    rows: list[dict[str, object]] = []
    for window_no, group in table.groupby("window", sort=True):
        records = [trade for trade in trades_all if str(trade["signal_name"]).endswith(f"window{window_no}")]
        summary = base.summarize_trades(records, float(group["fraction_start"].iloc[0]), float(group["fraction_end"].iloc[0]))
        summary.update({"window": int(window_no), "fraction_start": float(group["fraction_start"].iloc[0]), "fraction_end": float(group["fraction_end"].iloc[0])})
        rows.append(summary)
    report = {"protocol": "fixed V17 full-development selected candidate; three frozen forward subwindows", "entry": ENTRY, "config": CONFIG, "windows": rows}
    OUT.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(OUT / "rolling_summary.csv", index=False)
    pd.DataFrame(trades_all).to_csv(OUT / "rolling_trades.csv", index=False)
    table.to_csv(OUT / "symbol_window_summary.csv", index=False)
    (OUT / "ROLLING_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
