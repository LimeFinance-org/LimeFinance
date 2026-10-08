#!/usr/bin/env python3
"""V19 development-only exploration of higher targets with shorter holds.

V18 showed that TP3 has the largest development expectancy but loses the
required entry frequency when held for 96-120 hours.  This pre-registered
small grid tests whether shortening the holding window can recover frequency
without returning to a 1% target.  It intentionally stops at the 50% boundary:
the previously used second half is not used to choose V19 parameters.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v19_dev30"
v13.FORWARD_END_FRACTION = 0.50

v13.ENTRY_SPECS = (
    {"name": "w48_strict15", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx18", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 18.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx22", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.50},
    {"name": "w48_strict15_adx22_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.50},
)

# The grid is deliberately coarse: target size, stop size, and maximum hold
# are varied only at economically distinct levels.  No candidate can add to
# an adverse position.
v13.DCA_CONFIGS = (
    {"name": "a0_tp2_sl15_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.15, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl20_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl15_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.15, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp25_sl15_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.025, "stop_pct": 0.15, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp25_sl20_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.025, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl15_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.15, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl20_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl15_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.15, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp4_sl15_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.04, "stop_pct": 0.15, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
)


if __name__ == "__main__":
    v13.main()
