#!/usr/bin/env python3
"""Diagnostic-only frozen-OOS grid evaluation for the MTF ranker."""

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
    base.DATA = ROUND6
    fresh, data = base.build_dataset(symbols, test_start, test_end)
    fresh, labels, exits = base.label_all(fresh, data)
    fresh.reset_index(drop=True, inplace=True)
    fresh = add_time_features(augment(fresh, ROUND6))
    old = pd.read_csv(RESULTS / "mtf_candidate_events.csv")
    cached = np.load(base.RESULTS / "labels_and_exits.npz")
    train = old[(old.signal_time >= start) & (old.signal_time < dev_end)]
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    base.TOP_PER_DAY = 50
    rows: list[dict[str, object]] = []
    for config_index, (risk, hold) in enumerate(configs):
        scores = predict(train, fresh, (cached["labels"][train.index, config_index] > 0).astype(int), FEATURES)
        metric = base.select_and_measure(fresh, scores, labels[:, config_index], exits[:, config_index], test_start, test_end)
        rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, **metric, "selection_source": "development folds only; all-grid OOS diagnostic"})
        print(json.dumps(rows[-1], ensure_ascii=False, default=float), flush=True)
    pd.DataFrame(rows).to_csv(RESULTS / "round6_mtf_all_configs_oos.csv", index=False)
    print(json.dumps({"status": "PASS", "rows": len(rows), "real_orders_allowed": False}, ensure_ascii=False))


if __name__ == "__main__":
    main()
