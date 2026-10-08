#!/usr/bin/env python3
"""Frozen round-6 evaluation for the development-selected graded ranker."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from compare_variants import add_time_features

from compare_graded_ranker import FEATURES, _graded, predict
from micro_features import augment as add_micro
from mtf_ranker import augment as add_mtf
from rich_features import augment as add_rich


ROOT = base.ROOT
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_graded"
ROUND6 = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EXTENSION = ROOT / "strategy_ranked_research" / "results" / "round6_data_extension.json"
SELECTION = RESULTS / "graded_selection.json"


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    selection = json.loads(SELECTION.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    test_start = int(extension["old_end_ms"])
    test_end = int(extension["new_end_ms"])
    config_index = int(selection["selected_config_index"])
    risk = float(selection["risk_pct"]) / 100.0
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()

    base.DATA = ROUND6
    fresh, data = base.build_dataset(symbols, test_start, test_end)
    fresh, labels, exits = base.label_all(fresh, data)
    fresh.reset_index(drop=True, inplace=True)
    fresh = add_mtf(fresh, ROUND6)
    fresh = add_rich(fresh, ROUND6)
    fresh = add_micro(fresh, ROUND6)
    fresh = add_time_features(fresh)

    old = pd.read_csv(HERE / "results_micro" / "micro_candidate_events.csv")
    cached = np.load(base.RESULTS / "labels_and_exits.npz")
    train = old[(old.signal_time >= start) & (old.signal_time < dev_end)]
    train_y = _graded(cached["labels"][train.index, config_index], risk)
    scores = predict(train, fresh, train_y)
    base.TOP_PER_DAY = 50
    metric = base.select_and_measure(fresh, scores, labels[:, config_index], exits[:, config_index], test_start, test_end)
    output = {
        "status": "PASS", "model": "graded_return_lambdarank_mtf_micro",
        "config_index": config_index, "risk_pct": risk * 100,
        "hold_3m_bars": int(selection["hold_3m_bars"]), "selection_source": "development folds only",
        "metric": metric, "real_orders_allowed": False,
    }
    (RESULTS / "round6_graded_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
