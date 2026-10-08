#!/usr/bin/env python3
"""Evaluate the already-frozen ranked model on the new Binance Vision day."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import ranked_research as rr
from compare_variants import add_time_features, predict_variant


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
ROUND6 = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
OLD_AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EXTENSION = HERE / "results" / "round6_data_extension.json"
RESULTS = HERE / "results"


def main() -> None:
    audit = json.loads(OLD_AUDIT.read_text(encoding="utf-8"))
    extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    dev_start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_start = int(extension["old_end_ms"])
    oos_end = int(extension["new_end_ms"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()

    # The model is frozen from the prior development experiment.  Only the
    # data root changes; no OOS outcome is used to fit or select it.
    rr.DATA = ROUND6
    fresh_events, fresh_data = rr.build_dataset(symbols, oos_start, oos_end)
    fresh_events, fresh_labels, fresh_exits = rr.label_all(fresh_events, fresh_data)
    fresh_events.reset_index(drop=True, inplace=True)
    fresh_events = add_time_features(fresh_events)

    old_events = add_time_features(pd.read_csv(RESULTS / "candidate_events.csv"))
    cached = np.load(RESULTS / "labels_and_exits.npz")
    old_labels = cached["labels"]
    train = old_events[(old_events.signal_time >= dev_start) & (old_events.signal_time < dev_end)]
    selected_config_index = 14  # 15%/15%, 240 x 3m bars, frozen by development folds
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    scores = predict_variant(
        "separate_side", train, fresh_events,
        (old_labels[train.index, selected_config_index] > 0).astype(int), features,
    )
    rr.TOP_PER_DAY = 50
    metric = rr.select_and_measure(
        fresh_events, scores, fresh_labels[:, selected_config_index], fresh_exits[:, selected_config_index], oos_start, oos_end,
    )
    output = {
        "status": "PASS", "data": str(ROUND6), "oos_start_ms": oos_start, "oos_end_ms": oos_end,
        "model": "separate_side_logit_with_time_features",
        "config_index": selected_config_index, "risk_pct": 15.0, "hold_3m_bars": 240,
        "selection_source": "prior development folds only; no round6 outcomes read before evaluation",
        "metric": metric, "real_orders_allowed": False,
    }
    (RESULTS / "round6_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
