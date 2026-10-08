#!/usr/bin/env python3
"""Second, structurally constrained path-outcome experiment.

The first path-outcome run proved that a 1% target with a 5% stop can still
look excellent by win rate while losing after a small forward degradation.
This wrapper keeps the same frozen protocol and simulator, but constrains the
new candidate set so the main execution target is aligned with the model's
TP3%/SL5% path label.  It writes to a separate result folder.
"""

from __future__ import annotations

import pickle
from pathlib import Path

import path_outcome_dca as experiment


ROOT = Path(__file__).resolve().parent
experiment.OUT = ROOT / "results_path_outcome_v2"
experiment.OUT.mkdir(parents=True, exist_ok=True)

# Do not re-test the small-target label in this iteration.  The model and the
# principal execution target describe the same TP/SL path.
experiment.PATH_MODEL_SPECS = (
    {"name": "path_tp3_sl5_h48", "tp_pct": 0.03, "stop_pct": 0.05, "hold_hours": 48},
)

# The aligned pair is the primary test.  Wider ladders remain as a small,
# predeclared control group, not an open-ended search.
experiment.DCA_CONFIGS = (
    {
        "name": "noadd_tp3_sl5",
        "interval_pct": 0.03,
        "multiplier": 1.2,
        "max_adds": 0,
        "tp_pct": 0.03,
        "stop_pct": 0.05,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a1_i3_m1.2_tp3_sl5",
        "interval_pct": 0.03,
        "multiplier": 1.2,
        "max_adds": 1,
        "tp_pct": 0.03,
        "stop_pct": 0.05,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a1_i3_m1.5_tp3_sl5",
        "interval_pct": 0.03,
        "multiplier": 1.5,
        "max_adds": 1,
        "tp_pct": 0.03,
        "stop_pct": 0.05,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a3_i3_m1.2_tp3_sl10",
        "interval_pct": 0.03,
        "multiplier": 1.2,
        "max_adds": 3,
        "tp_pct": 0.03,
        "stop_pct": 0.10,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a3_i4_m1.5_tp5_sl15",
        "interval_pct": 0.04,
        "multiplier": 1.5,
        "max_adds": 3,
        "tp_pct": 0.05,
        "stop_pct": 0.15,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a5_i3_m1.5_tp5_sl20",
        "interval_pct": 0.03,
        "multiplier": 1.5,
        "max_adds": 5,
        "tp_pct": 0.05,
        "stop_pct": 0.20,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
)


def main() -> None:
    # Reuse only the already-trained TP3/SL5 model from the first experiment;
    # it was trained exclusively on the first 20% and is identical to the
    # model this constrained run would fit.
    cached_source = ROOT / "results_path_outcome" / "path_models.pkl"
    cached_target = experiment.OUT / "path_models.pkl"
    if not cached_target.exists() and cached_source.exists():
        with cached_source.open("rb") as handle:
            old_models = pickle.load(handle)
        model = old_models.get("path_tp3_sl5_h48")
        if model is not None:
            with cached_target.open("wb") as handle:
                pickle.dump({"path_tp3_sl5_h48": model}, handle, protocol=pickle.HIGHEST_PROTOCOL)
    experiment.main()


if __name__ == "__main__":
    main()
