#!/usr/bin/env python3
"""Freeze and evaluate the timestamp-rank selection on the untouched OOS."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import causal_model_selection as cms
from timestamp_rank_causal import select_timestamp


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_timestamp_rank"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
STEP = 180_000


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    selection = json.loads((RESULTS / "selection.json").read_text(encoding="utf-8"))
    variant = str(selection["selected_variant"])
    config_index = int(selection["selected_config_index"])
    top_k = int(selection["top_k_per_timestamp"])
    events = pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv")
    cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    labels, exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in cms.base.RISKS for hold in cms.base.HOLDS]
    _, hold = configs[config_index]
    purge = (hold + 1) * STEP
    cutoff = dev_end - purge
    train = events[(events.signal_time >= start_ms) & (events.signal_time < cutoff)].copy()
    train_y = (labels[train.index, config_index] > 0).astype(np.int8)
    models = cms.train_models(train, train_y, variant)
    scores = cms.score_models(models, events)
    metric = select_timestamp(events, scores, labels[:, config_index], exits[:, config_index], dev_end, study_end, top_k)
    output = {
        "selection": selection,
        "frozen_training_rows": int(len(train)),
        "purge_hours": purge / 3_600_000,
        "old_oos": metric,
        "target_met_old_oos": bool(metric.get("signals_min_day", 0) >= 50 and metric.get("net_sum_pct", 0.0) >= 100.0),
        "real_orders_allowed": False,
    }
    (RESULTS / "frozen_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()

