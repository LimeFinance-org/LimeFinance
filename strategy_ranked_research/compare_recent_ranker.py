#!/usr/bin/env python3
"""Development-only test of fixed recent-history training windows."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

import ranked_research as rr
from compare_ranker import predict
from compare_variants import add_time_features


RESULTS = rr.RESULTS
CONFIGS_TO_TEST = (1, 6, 9, 12)
WINDOW_DAYS = (3, 5, 7, 10, None)


def main() -> None:
    audit = json.loads(rr.EMA_AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(RESULTS / "candidate_events.csv"))
    cached = np.load(RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    rr.TOP_PER_DAY = 50
    for window_days in WINDOW_DAYS:
        for config_index in CONFIGS_TO_TEST:
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                fit_start = train_start if window_days is None else max(train_start, train_end - window_days * 86_400_000)
                train = events[(events.signal_time >= fit_start) & (events.signal_time < train_end)]
                scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), features)
                metric = rr.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
                rows.append({"window_days": window_days if window_days is not None else "all", "config_index": config_index, "fold": fold_index, **metric})
            print(f"finished window={window_days} config={config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "recent_ranker_development_folds.csv", index=False)
    summary = frame.groupby(["window_days", "config_index"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "window_days", "config_index"],
        ascending=[False, False, False, True, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = (summary.window_days.astype(str) == str(selected.window_days)) & (summary.config_index == int(selected.config_index))
    summary.to_csv(RESULTS / "recent_ranker_development_summary.csv", index=False)
    window = None if str(selected.window_days) == "all" else int(selected.window_days)
    fit_start = start_ms if window is None else max(start_ms, dev_end - window * 86_400_000)
    train = events[(events.signal_time >= fit_start) & (events.signal_time < dev_end)]
    config_index = int(selected.config_index)
    scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), features)
    old_oos = rr.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_window_days": window if window is not None else "all",
        "selected_config_index": config_index, "risk_pct": (rr.RISKS[config_index // len(rr.HOLDS)] * 100),
        "hold_3m_bars": rr.HOLDS[config_index % len(rr.HOLDS)], "selection_rule": "development folds only",
        "development_selected": selected.to_dict(), "old_oos_diagnostic": old_oos, "real_orders_allowed": False,
    }
    (RESULTS / "recent_ranker_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
