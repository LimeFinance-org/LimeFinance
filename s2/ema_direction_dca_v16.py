#!/usr/bin/env python3
"""V16 noise-filter and add-cap experiment.

V15 showed that the strict 15m EMA stack plus a shorter 5m channel produced
enough signals, but most of the net edge came from many tiny target wins.
This runner keeps the V15 execution model unchanged and tests a small,
predeclared grid for the two likely failure modes:

* ADX or EMA-spread/ATR filters for sideways/noisy regimes;
* zero versus three adds, a shorter/longer timeout, and a smaller target.

The grid is intentionally small and fixed before the forward section is
read.  It is a research runner only; the shared V13 simulator still keeps
next-open execution, completed higher-timeframe candles, fees, slippage,
gap-aware stop handling, and same-symbol overlap protection.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v16_30"

# Fixed pre-registration: only standard regime filters are varied.  The
# strict EMA34/60/80/200 direction is retained for every candidate.
v13.ENTRY_SPECS = (
    {"name": "w48_strict15", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx18", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 18.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx22", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_spread25", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.25},
    {"name": "w48_strict15_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.50},
    {"name": "w48_strict15_confirm", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": True, "adx_min": 0.0, "spread_atr_min": 0.0},
)

# The base V15 candidate is included as a control.  DCA is capped at three;
# five adds were already shown to add little benefit while increasing tail
# capital, so they are not re-searched here.
v13.DCA_CONFIGS = (
    {"name": "a0_tp1_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp1_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.01, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp1_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp1_sl25_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.01, "stop_pct": 0.25, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp05_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.005, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
)


if __name__ == "__main__":
    v13.main()
