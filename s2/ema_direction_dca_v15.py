#!/usr/bin/env python3
"""V15 pre-registered strict-EMA refinement.

This thin runner reuses the audited V13 simulator and changes only the
candidate grid.  All entries use the full 15m EMA34/60/80/200 stack.  The
search varies the sensitive 5m channel, holding time and DCA cap in a small
fixed grid, with the same two development folds and frozen forward protocol.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v15_30"

# The grid is fixed before reading any V15 forward result.  It targets the
# known failure modes (timeouts, noisy channel touches and deep adds) without
# introducing a learned threshold.
v13.ENTRY_SPECS = (
    {"name": "w48_strict15", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w96_strict15_t0", "window": 96, "touch": 0.0, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w96_strict15_t025", "window": 96, "touch": 0.0025, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w96_strict15_t05", "window": 96, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w96_strict15_t1", "window": 96, "touch": 0.01, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w96_strict15_confirm", "window": 96, "touch": 0.005, "trend": "strict15", "confirm": True, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w144_strict15", "window": 144, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w288_strict15", "window": 288, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
)

v13.DCA_CONFIGS = (
    {"name": "a0_tp1_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a2_tp1_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 2, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp1_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a5_tp1_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp1_sl15_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.01, "stop_pct": 0.15, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp1_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.01, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp1_sl20_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp05_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.005, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp15_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.015, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_tp1_sl20_h120", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 120, "opposite_bars": 0, "exit_mode": "none"},
)


if __name__ == "__main__":
    v13.main()
