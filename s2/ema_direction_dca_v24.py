#!/usr/bin/env python3
"""Frozen V24 candidate from the full-universe V22 development search.

This wrapper deliberately contains one configuration only.  It is intended
for reproducible shadow/live-signal generation and audit, not for placing
orders by itself.  The execution model remains the research model in V13:
completed 5m signal candle, next-open fill, fees/slippage, one position per
symbol, no adverse additions, and the 50%-100% segment as frozen forward data.
"""

from __future__ import annotations

import ema_direction_dca_v13 as v13


v13.OUT = v13.ROOT / "results_ema_dca_v24_fixed"

v13.ENTRY_SPECS = (
    {
        "name": "w48_strict15_spread50",
        "window": 48,
        "touch": 0.005,
        "trend": "strict15",
        "confirm": False,
        "adx_min": 0.0,
        "spread_atr_min": 0.50,
        "mid_min_pct": 0.0,
    },
)

v13.DCA_CONFIGS = (
    {
        "name": "a0_tp2_sl15_h96",
        "interval_pct": 0.03,
        "multiplier": 1.5,
        "max_adds": 0,
        "tp_pct": 0.02,
        "stop_pct": 0.15,
        "hold_hours": 96,
        "opposite_bars": 0,
        "exit_mode": "none",
    },
)


if __name__ == "__main__":
    v13.main()
