#!/usr/bin/env python3
"""V21: use frozen channel-midline room as an entry-quality filter.

The top/bottom reversal already computes a midline at the signal candle.  V21
does not let that midline drift or act as a future-looking exit; it only tests
whether enough room exists between the signal close and the frozen midline.
This is a small, pre-registered filter grid intended to reduce timeout losses
while preserving the fixed-target execution model and the no-add rule.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v21_30"

v13.ENTRY_SPECS = tuple(
    {
        "name": f"w48_strict15{suffix}_mid{mid:g}",
        "window": 48,
        "touch": 0.005,
        "trend": "strict15",
        "confirm": False,
        "adx_min": adx,
        "spread_atr_min": spread,
        "mid_min_pct": mid,
    }
    for suffix, adx, spread in (
        ("", 0.0, 0.0),
        ("_adx22", 22.0, 0.0),
        ("_spread50", 0.0, 0.50),
        ("_adx22_spread50", 22.0, 0.50),
    )
    for mid in (0.0, 0.005, 0.01, 0.02)
)

v13.DCA_CONFIGS = (
    {"name": "a0_tp15_sl15_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.015, "stop_pct": 0.15, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl15_h72", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.15, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp2_sl15_h96", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.02, "stop_pct": 0.15, "hold_hours": 96, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a0_tp3_sl20_h48", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
)


if __name__ == "__main__":
    v13.main()
