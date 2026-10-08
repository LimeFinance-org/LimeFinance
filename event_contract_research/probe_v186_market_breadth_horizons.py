#!/usr/bin/env python3
"""Run the predeclared 5m market-breadth horizon family.

V186 evaluates the same 16 threshold policies over 5m/15m/30m/60m
cross-sectional breadth horizons.  Each run is still selected only on the
earliest validation quarter; this driver is only a reproducible batch runner.
The combined horizon selection is performed by the companion audit below.
"""

from __future__ import annotations

import sys
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v184_market_regime_threshold as v184  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v186"
MARKET_FEATURE_PATH = MODULE_DIR / "results_v183" / "market_features_5m_v183.csv"
HORIZONS = (
    ("5m", "market_breadth_1"),
    ("15m", "market_breadth_3"),
    ("30m", "market_breadth_6"),
    ("60m", "market_breadth_12"),
)


if __name__ == "__main__":
    for label, column in HORIZONS:
        v184.RESULTS_DIR = RESULTS_DIR
        v184.MARKET_FEATURE_PATH = MARKET_FEATURE_PATH
        v184.RUN_VERSION = f"v186_{label}"
        v184.MARKET_BREADTH_COLUMN = column
        v184.MARKET_INTERVAL_LABEL = "5m source / " + label + " horizon"
        v184.main()
