#!/usr/bin/env python3
"""V22: test tighter fixed stops against the V18 entry family.

The 2% target increased per-trade return, but the 15% stop makes each losing
trade disproportionately expensive.  V22 pre-registers a narrow stop grid
for 1.5% and 2% targets at 72/96 hours.  It keeps the same EMA/channel entry
families, no adverse additions, and the same development/forward protocol.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v22_30"

v13.ENTRY_SPECS = (
    {"name": "w48_strict15", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_adx22", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.0},
    {"name": "w48_strict15_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.50},
    {"name": "w48_strict15_adx22_spread50", "window": 48, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.50},
)

v13.DCA_CONFIGS = tuple(
    {
        "name": f"a0_tp{tp * 100:g}_sl{stop * 100:g}_h{hold:g}",
        "interval_pct": 0.03,
        "multiplier": 1.5,
        "max_adds": 0,
        "tp_pct": tp,
        "stop_pct": stop,
        "hold_hours": hold,
        "opposite_bars": 0,
        "exit_mode": "none",
    }
    for tp in (0.015, 0.02)
    for stop in (0.05, 0.08, 0.10, 0.12, 0.15)
    for hold in (72, 96)
)


if __name__ == "__main__":
    v13.main()
