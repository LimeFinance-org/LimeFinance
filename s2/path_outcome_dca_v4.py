#!/usr/bin/env python3
"""Fast 30-symbol high-confidence threshold screen.

This is intentionally a small, predeclared follow-up to v3.  It tests only
probability thresholds near the theoretical break-even levels of the wider
TP/SL ladders, with no extra trend-gate search.  Use v3's CLI to run a
deterministic subset and a frozen forward segment.
"""

from __future__ import annotations

import sys

import path_outcome_dca_v3 as experiment


experiment.GATES = ({"name": "none"},)
experiment.THRESHOLDS = (0.70, 0.75, 0.80, 0.85, 0.90)
experiment.DCA_CONFIGS = (
    {
        "name": "noadd_tp3_sl10", "interval_pct": 0.03, "multiplier": 1.2,
        "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.10,
        "hold_hours": 48, "opposite_bars": 2,
    },
    {
        "name": "a1_i3_m1.2_tp3_sl10", "interval_pct": 0.03, "multiplier": 1.2,
        "max_adds": 1, "tp_pct": 0.03, "stop_pct": 0.10,
        "hold_hours": 48, "opposite_bars": 2,
    },
    {
        "name": "a3_i3_m1.2_tp3_sl10", "interval_pct": 0.03, "multiplier": 1.2,
        "max_adds": 3, "tp_pct": 0.03, "stop_pct": 0.10,
        "hold_hours": 48, "opposite_bars": 2,
    },
    {
        "name": "a3_i4_m1.5_tp5_sl15", "interval_pct": 0.04, "multiplier": 1.5,
        "max_adds": 3, "tp_pct": 0.05, "stop_pct": 0.15,
        "hold_hours": 48, "opposite_bars": 2,
    },
)


if __name__ == "__main__":
    # Keep wrapper invocation simple while making the quick-test scope
    # explicit and reusing the already trained v3 model.
    sys.argv = [
        sys.argv[0],
        "--limit", "30",
        "--out", "s2/results_path_outcome_v4_30",
        "--model-source", "s2/results_path_outcome_v3/path_models.pkl",
    ]
    experiment.main()
