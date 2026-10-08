#!/usr/bin/env python3
"""V20: pre-registered entry-window search for higher trade expectancy.

The V18 exit test increased per-trade return, but timeout and stop losses still
consume much of the edge.  V20 keeps the target/stop family small and varies
only the rolling top/bottom lookback (24/48/72 five-minute bars) and the
previously audited direction filters.  This tests whether entry location, not
larger leverage or adverse additions, can improve expectancy.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v20_30"

v13.ENTRY_SPECS = tuple(
    {
        "name": f"w{window}_strict15{suffix}",
        "window": window,
        "touch": 0.005,
        "trend": "strict15",
        "confirm": False,
        "adx_min": adx,
        "spread_atr_min": spread,
    }
    for window in (24, 48, 72)
    for suffix, adx, spread in (
        ("", 0.0, 0.0),
        ("_adx22", 22.0, 0.0),
        ("_spread50", 0.0, 0.50),
        ("_adx22_spread50", 22.0, 0.50),
    )
)

# Controls and higher-expectancy candidates.  No adverse additions are
# allowed, so a selected result cannot be explained by martingale exposure.
v13.DCA_CONFIGS = (
    {"name": "a0_tp15_sl15_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.015, "stop_pct": 0.15, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl15_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.15, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl15_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.15, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl15_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.15, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl20_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
)


if __name__ == "__main__":
    v13.main()
