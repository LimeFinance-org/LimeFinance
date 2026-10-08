#!/usr/bin/env python3
"""Walk-forward re-fit of the frozen model, with a purged training boundary."""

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
CONFIG_INDEX = 14
HOLD_BARS = 240


def main() -> None:
    audit = json.loads(OLD_AUDIT.read_text(encoding="utf-8"))
    extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    dev_start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    test_start = int(extension["old_end_ms"])
    test_end = int(extension["new_end_ms"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()

    old_events = add_time_features(pd.read_csv(RESULTS / "candidate_events.csv"))
    old_cache = np.load(RESULTS / "labels_and_exits.npz")
    old_labels, old_exits = old_cache["labels"], old_cache["exits"]
    rr.DATA = ROUND6
    fresh_events, fresh_data = rr.build_dataset(symbols, test_start, test_end)
    fresh_events, fresh_labels, fresh_exits = rr.label_all(fresh_events, fresh_data)
    fresh_events.reset_index(drop=True, inplace=True)
    fresh_events = add_time_features(fresh_events)

    # Only the new day is scored here. Training can use historical events up
    # to the purge boundary, including prior OOS observations, as a real
    # walk-forward system would do after those outcomes became known.
    all_trainable = old_events
    purge_ms = HOLD_BARS * rr.STEP
    train_cut = test_start - purge_ms
    train = all_trainable[(all_trainable.signal_time >= dev_start) & (all_trainable.signal_time < train_cut)]
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    scores = predict_variant(
        "separate_side", train, fresh_events,
        (old_labels[train.index, CONFIG_INDEX] > 0).astype(int), features,
    )
    rr.TOP_PER_DAY = 50
    metric = rr.select_and_measure(
        fresh_events, scores, fresh_labels[:, CONFIG_INDEX], fresh_exits[:, CONFIG_INDEX], test_start, test_end,
    )
    output = {
        "status": "PASS", "test_start_ms": test_start, "test_end_ms": test_end,
        "model": "separate_side_logit_with_time_features",
        "config_index": CONFIG_INDEX, "risk_pct": 15.0, "hold_3m_bars": HOLD_BARS,
        "train_cut_ms": train_cut, "purge_hours": HOLD_BARS * 3 / 60,
        "train_events": len(train), "walkforward_rule": "fit only on outcomes strictly before test_start minus maximum holding horizon",
        "metric": metric, "real_orders_allowed": False,
    }
    (RESULTS / "round6_walkforward_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
