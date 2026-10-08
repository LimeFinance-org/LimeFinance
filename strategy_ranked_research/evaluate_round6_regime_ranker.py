#!/usr/bin/env python3
"""Evaluate the development-selected regime-separated ranker on round-6 data."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

import ranked_research as rr
from compare_regime_ranker import REGIME_THRESHOLD, predict
from compare_variants import add_time_features


ROOT = rr.ROOT
ROUND6 = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EXTENSION = rr.RESULTS / "round6_data_extension.json"
SELECTION = rr.RESULTS / "regime_ranker_selection.json"


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    selection = json.loads(SELECTION.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    test_start = int(extension["old_end_ms"])
    test_end = int(extension["new_end_ms"])
    config_index = int(selection["selected_config_index"])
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
    train_y = (cached["labels"][train.index, config_index] > 0).astype(int)
    scores = predict(train, fresh, train_y, features)

    rr.TOP_PER_DAY = 50
    metric = rr.select_and_measure(
        fresh, scores, labels[:, config_index], exits[:, config_index], test_start, test_end,
    )
    output = {
        "status": "PASS",
        "model": "lambdarank_regime_separated",
        "config_index": config_index,
        "regime_threshold": REGIME_THRESHOLD,
        "risk_pct": float(selection["risk_pct"]),
        "hold_3m_bars": int(selection["hold_bars"]),
        "selection_source": "development folds only",
        "metric": metric,
        "real_orders_allowed": False,
    }
    out = rr.RESULTS / "round6_regime_ranker_oos.json"
    out.write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
