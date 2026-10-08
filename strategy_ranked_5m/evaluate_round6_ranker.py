#!/usr/bin/env python3
"""Evaluate the development-selected daily ranker on fresh round-6 data."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

import ranked_research as rr
from compare_ranker import predict
from compare_variants import add_time_features


ROOT = rr.ROOT
ROUND6 = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EXTENSION = ROOT / "strategy_ranked_research" / "results" / "round6_data_extension.json"


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    test_start = int(extension["old_end_ms"])
    test_end = int(extension["new_end_ms"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    rr.DATA = ROUND6
    fresh, data = rr.build_dataset(symbols, test_start, test_end)
    fresh, labels, exits = rr.label_all(fresh, data)
    fresh.reset_index(drop=True, inplace=True)
    fresh = add_time_features(fresh)
    old = add_time_features(pd.read_csv(rr.RESULTS / "candidate_events.csv"))
    cached = np.load(rr.RESULTS / "labels_and_exits.npz")
    config_index = 3
    train = old[(old.signal_time >= start) & (old.signal_time < dev_end)]
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    scores = predict(train, fresh, (cached["labels"][train.index, config_index] > 0).astype(int), features)
    rr.TOP_PER_DAY = 50
    metric = rr.select_and_measure(fresh, scores, labels[:, config_index], exits[:, config_index], test_start, test_end)
    output = {
        "status": "PASS", "model": "lambdarank_separate_side", "config_index": config_index,
        "risk_pct": 3.0, "hold_3m_bars": 12, "selection_source": "development folds only",
        "metric": metric, "real_orders_allowed": False,
    }
    (rr.RESULTS / "round6_ranker_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
