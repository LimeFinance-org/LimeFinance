#!/usr/bin/env python3
"""Development-only diagnostic for causal single-feature rankings."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

import ranked_research as rr
from compare_variants import add_time_features


def main() -> None:
    audit = json.loads(rr.EMA_AUDIT.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(rr.RESULTS / "candidate_events.csv"))
    cached = np.load(rr.RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    dev_span = dev_end - start
    folds = [
        (start + dev_span * 4 // 10, start + dev_span * 5 // 10),
        (start + dev_span * 5 // 10, start + dev_span * 6 // 10),
        (start + dev_span * 6 // 10, start + dev_span * 7 // 10),
    ]
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    # Fixed, causal score recipes.  The combinations are deliberately simple
    # so this diagnostic cannot hide a high-dimensional search.
    recipes: dict[str, np.ndarray] = {
        feature: events[feature].to_numpy(float) for feature in features
    }
    recipes.update({
        "trend_plus_stack": events.trend_alignment.to_numpy(float) + 0.5 * events.ema_stack.to_numpy(float),
        "trend_plus_slope": events.trend_alignment.to_numpy(float) + 0.25 * events.slope34.to_numpy(float) + 0.25 * events.slope80.to_numpy(float),
        "trend_stack_slope": events.trend_alignment.to_numpy(float) + events.ema_stack.to_numpy(float) + 0.25 * events.slope34.to_numpy(float) + 0.25 * events.slope80.to_numpy(float),
        "trend_minus_extension": events.trend_alignment.to_numpy(float) + events.ema_stack.to_numpy(float) - 0.25 * np.abs(events.price_ema34.to_numpy(float)),
        "trend_body_location": events.trend_alignment.to_numpy(float) + 0.5 * events.body_side.to_numpy(float) + 0.5 * events.close_location_side.to_numpy(float),
    })
    rows: list[dict[str, object]] = []
    rr.TOP_PER_DAY = 50
    for config_index in (1, 6, 9, 12):
        for name, score in recipes.items():
            metrics = []
            for fold, (val_start, val_end) in enumerate(folds, start=1):
                metrics.append(rr.select_and_measure(events, score, labels[:, config_index], exits[:, config_index], val_start, val_end))
            rows.append({
                "config_index": config_index,
                "recipe": name,
                "folds": len(metrics),
                "mean_win_rate_pct": float(np.mean([m["win_rate_pct"] for m in metrics])),
                "min_win_rate_pct": float(np.min([m["win_rate_pct"] for m in metrics])),
                "mean_net_sum_pct": float(np.mean([m["net_sum_pct"] for m in metrics])),
                "min_net_sum_pct": float(np.min([m["net_sum_pct"] for m in metrics])),
                "min_signals_per_day": int(np.min([m["signals_min_day"] for m in metrics])),
            })
    frame = pd.DataFrame(rows)
    frame.to_csv(rr.RESULTS / "univariate_development_diagnostic.csv", index=False)
    print(frame.sort_values(["config_index", "min_net_sum_pct"], ascending=[True, False]).groupby("config_index").head(10).to_string(index=False))


if __name__ == "__main__":
    main()
