#!/usr/bin/env python3
"""V17 pre-registered regime-combination and exit-grid test.

The V16 audits found that the edge is stronger without adverse additions and
that either 15m ADX or EMA-spread/ATR can remove some noisy entries.  V17
tests their intersection and a small, fixed exit grid.  It does not search
over DCA sizing: every candidate is deliberately max_adds=0.

The development/forward protocol is inherited from V13: development is two
folds inside bars 20%-50%, and the selected candidate is evaluated once on
the frozen 50%-100% segment.  All executions remain next-open with fees,
slippage, completed 15m candles, and gap-aware stop/target handling.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v17_30"

# Fixed before inspecting any V17 forward output.  The first five are the
# already-audited controls; the last three test only intersections of the
# same two standard regime filters.
v13.ENTRY_SPECS = (
    {"name": "w48_strict15", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx18", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 18.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx22", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_spread25", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.25},
    {"name": "w48_strict15_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.50},
    {"name": "w48_strict15_adx18_spread25", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 18.0, "spread_atr_min": 0.25},
    {"name": "w48_strict15_adx22_spread25", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.25},
    {"name": "w48_strict15_adx22_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.50},
)

# Fixed exit grid.  TP/SL values are gross percentages from the current
# average entry; no configuration can add to an adverse position.
v13.DCA_CONFIGS = (
    {"name": "a0_tp1_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp1_sl20_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp1_sl15_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.15, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp1_sl25_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.25, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp1_sl25_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.01, "stop_pct": 0.25, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp15_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.015, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl25_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.25, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
)


if __name__ == "__main__":
    v13.main()
