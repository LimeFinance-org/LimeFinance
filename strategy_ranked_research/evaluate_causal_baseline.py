#!/usr/bin/env python3
"""Development-fold audit of the ranker with real-time chronological selection."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

import ranked_research as rr
from causal_selection import select_and_measure_causal, threshold_from_history
from compare_ranker import predict
from compare_variants import add_time_features


def main() -> None:
    audit = json.loads(rr.EMA_AUDIT.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(rr.RESULTS / "candidate_events.csv"))
    cached = np.load(rr.RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    config_index = 9
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    span = dev_end - start
    folds = [
        (start, start + span * 4 // 10, start + span * 5 // 10),
        (start, start + span * 5 // 10, start + span * 6 // 10),
        (start, start + span * 6 // 10, start + span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for raw_per_day in (100, 150, 200, 300, 400):
        for fold, (train_start, train_end, val_end) in enumerate(folds, start=1):
            train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
            scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), features)
            threshold = threshold_from_history(events, scores, train_start, train_end, raw_per_day)
            metric = select_and_measure_causal(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end, threshold)
            rows.append({"raw_signals_per_day": raw_per_day, "fold": fold, "threshold": threshold, **metric})
    frame = pd.DataFrame(rows)
    frame.to_csv(rr.RESULTS / "causal_baseline_development.csv", index=False)
    print(frame.groupby("raw_signals_per_day", as_index=False).agg(
        mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    ).to_string(index=False))


if __name__ == "__main__":
    main()
