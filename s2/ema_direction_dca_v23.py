#!/usr/bin/env python3
"""V23: EMA-direction invalidation exits for the frozen V22 entry family.

V22's remaining losses are concentrated in positions that outlive the
15-minute EMA direction.  V23 pre-registers only the exit confirmation length
(1/2/3 completed 15m direction candles) and two already-tested target sizes.
It does not add, re-enter, or use future candles; an exit signal is scheduled
at the next 5m open exactly like the existing opposite-signal accounting.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v23_30"

v13.ENTRY_SPECS = (
    {"name": "w48_strict15", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx22", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.50},
    {"name": "w48_strict15_adx22_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.50},
)

v13.DCA_CONFIGS = tuple(
    {
        "name": f"a0_tp{tp * 100:g}_sl15_h96_ema{bars}",
        "interval_pct": 0.03,
        "multiplier": 1.5,
        "max_adds": 0,
        "tp_pct": tp,
        "stop_pct": 0.15,
        "hold_hours": 96,
        "opposite_bars": bars,
        "exit_mode": "ema",
    }
    for tp in (0.015, 0.02)
    for bars in (1, 2, 3)
)


if __name__ == "__main__":
    v13.main()
