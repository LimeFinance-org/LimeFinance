#!/usr/bin/env python3
"""V18: frozen, small-grid optimization for higher net PnL per trade.

V17 showed that the 1% target maximizes hit rate but leaves very little net
profit per completed order.  V18 therefore pre-registers a narrow target and
holding-time grid, keeps the 15m EMA direction and the already-audited regime
filters, and forbids adverse additions.  Selection is by pooled development
PnL per completed trade, subject to the existing frequency, win-rate, positive
PnL, and profit-factor gates.  The 50%-100% segment remains a single frozen
forward test.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v18_30"

# The entry grid is deliberately smaller than a general parameter search.  It
# contains the unfiltered control and only the ADX/spread filters audited in
# V16/V17, so the exit change remains the main experiment.
v13.ENTRY_SPECS = (
    {"name": "w48_strict15", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx18", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 18.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx22", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.50},
    {"name": "w48_strict15_adx22_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.50},
)

# Gross target/stop percentages are measured from the entry price.  Every
# candidate has max_adds=0: increasing order expectancy must not come from
# hidden martingale exposure or extra capital requirements.
v13.DCA_CONFIGS = (
    {"name": "a0_tp1_sl25_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.25, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp15_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.015, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp15_sl25_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.015, "stop_pct": 0.25, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl25_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.25, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl25_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.25, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl25_h120", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.25, "hold_hours": 120, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl20_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.20, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl15_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.15, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp15_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.015, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
)


if __name__ == "__main__":
    v13.main()
