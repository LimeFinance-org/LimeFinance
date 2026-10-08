#!/usr/bin/env python3
"""V185 wrapper: apply the frozen V184 nested probe to 5m market breadth.

The policy family and outer guard are unchanged from V184.  Only the causal
market-state source changes from completed 15m bars to completed 5m bars; the
tested state is the 60-minute breadth column (12 x 5m bars).
"""

from __future__ import annotations

import sys
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v184_market_regime_threshold as v184  # noqa: E402


v184.RESULTS_DIR = MODULE_DIR / "results_v185"
v184.MARKET_FEATURE_PATH = MODULE_DIR / "results_v183" / "market_features_5m_v183.csv"
v184.RUN_VERSION = "v185"
v184.MARKET_BREADTH_COLUMN = "market_breadth_12"
v184.MARKET_INTERVAL_LABEL = "5m"


if __name__ == "__main__":
    raise SystemExit(v184.main())
