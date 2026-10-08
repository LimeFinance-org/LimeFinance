#!/usr/bin/env python3
"""Development-only MTF ranker trained on near-full-target outcomes."""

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

from mtf_ranker import FEATURES, augment


ROOT = base.ROOT
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(RESULTS / "mtf_candidate_events.csv"))
    cached = np.load(base.RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    selected_indices = (6, 9, 12)
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    base.TOP_PER_DAY = 50
    for config_index in selected_indices:
        risk, hold = configs[config_index]
        target_threshold = risk * 0.8
        target_hit = labels[:, config_index] >= target_threshold
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
            scores = predict(train, events, target_hit[train.index].astype(int), FEATURES)
            metric = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
            rows.append({
                "config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold,
                "target_threshold_pct": target_threshold * 100, "train_target_hit_rate_pct": float(target_hit[train.index].mean() * 100),
                "fold": fold_index, **metric,
            })
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "mtf_targethit_development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "risk_pct", "hold_3m_bars", "target_threshold_pct"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    selected = summary.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "config_index"], ascending=[False, False, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "mtf_targethit_development_summary.csv", index=False)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    config_index = int(selected.config_index)
    risk = configs[config_index][0]
    scores = predict(train, events, (labels[train.index, config_index] >= risk * 0.8).astype(int), FEATURES)
    old_oos = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_config_index": config_index,
        "risk_pct": configs[config_index][0] * 100, "hold_3m_bars": configs[config_index][1],
        "target_threshold_pct_of_risk": 80.0, "selection_rule": "development folds only",
        "development_selected": selected.to_dict(), "old_oos_diagnostic": old_oos,
        "real_orders_allowed": False,
    }
    (RESULTS / "mtf_targethit_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
