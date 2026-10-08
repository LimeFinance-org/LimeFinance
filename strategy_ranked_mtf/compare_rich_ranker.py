#!/usr/bin/env python3
"""Development-only ranker using richer causal lower/higher-TF features."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from compare_ranker import predict
from compare_variants import add_time_features

from mtf_ranker import FEATURES as MTF_FEATURES, augment as add_mtf
from rich_features import RICH_FEATURES, augment as add_rich


ROOT = base.ROOT
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_rich"
RESULTS.mkdir(parents=True, exist_ok=True)
FEATURES = MTF_FEATURES + RICH_FEATURES


def main() -> None:
    audit = json.loads(base.EMA_AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    raw = pd.read_csv(base.RESULTS / "candidate_events.csv")
    events = add_rich(add_mtf(raw, ROOT / "kline_rolling_round5_day1"), ROOT / "kline_rolling_round5_day1")
    events = add_time_features(events)
    events.to_csv(RESULTS / "rich_candidate_events.csv", index=False)
    cached = np.load(base.RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    base.TOP_PER_DAY = 50
    for config_index, (risk, hold) in enumerate(configs):
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
            scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), FEATURES)
            metric = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
            rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "fold": fold_index, **metric})
        print(f"finished config {config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "rich_development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= base.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "config_index"],
        ascending=[False, False, False, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "rich_development_summary.csv", index=False)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    config_index = int(selected.config_index)
    scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), FEATURES)
    old_oos = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_config_index": config_index,
        "risk_pct": configs[config_index][0] * 100, "hold_3m_bars": configs[config_index][1],
        "feature_count": len(FEATURES), "selection_rule": "development folds only",
        "development_selected": selected.to_dict(), "old_oos_diagnostic": old_oos,
        "real_orders_allowed": False,
    }
    (RESULTS / "rich_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
