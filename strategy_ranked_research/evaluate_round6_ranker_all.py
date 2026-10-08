#!/usr/bin/env python3
"""Diagnostic: score every fixed ranker configuration on round-6 data.

This file does not select a deployable configuration.  The selection remains
the development-fold decision in compare_ranker.py; this is only a complete
frozen-OOS audit of the predefined risk/holding grid.
"""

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
EXTENSION = rr.RESULTS / "round6_data_extension.json"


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
    train = old[(old.signal_time >= start) & (old.signal_time < dev_end)]
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    rows: list[dict[str, object]] = []
    configs = [(risk, hold) for risk in rr.RISKS for hold in rr.HOLDS]
    rr.TOP_PER_DAY = 50
    for config_index, (risk, hold) in enumerate(configs):
        train_y = (cached["labels"][train.index, config_index] > 0).astype(int)
        scores = predict(train, fresh, train_y, features)
        metric = rr.select_and_measure(
            fresh, scores, labels[:, config_index], exits[:, config_index], test_start, test_end,
        )
        rows.append({
            "config_index": config_index,
            "risk_pct": risk * 100.0,
            "hold_3m_bars": hold,
            **metric,
            "selection_source": "development folds only; all-grid OOS diagnostic",
        })
        print(json.dumps(rows[-1], ensure_ascii=False, default=float), flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(rr.RESULTS / "round6_ranker_all_configs_oos.csv", index=False)
    print(json.dumps({"status": "PASS", "rows": len(frame), "real_orders_allowed": False}, ensure_ascii=False))


if __name__ == "__main__":
    main()
