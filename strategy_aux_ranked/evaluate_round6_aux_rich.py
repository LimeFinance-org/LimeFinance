#!/usr/bin/env python3
"""Frozen round-6 evaluation for the cross-universe rich-feature ranker."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from compare_variants import add_time_features

from aux_rich_ranker import FEATURES, KLINE, load_events, predict
from micro_features import augment as add_micro
from mtf_ranker import augment as add_mtf
from rich_features import augment as add_rich


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_rich"
ROUND6 = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EXTENSION = ROOT / "strategy_ranked_research" / "results" / "round6_data_extension.json"
SELECTION = RESULTS / "aux_rich_selection.json"


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    selection = json.loads(SELECTION.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    test_start = int(extension["old_end_ms"])
    test_end = int(extension["new_end_ms"])
    config_index = int(selection["selected_config_index"])
    hold = int(selection["hold_3m_bars"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    aux_events = load_events()
    aux_labels = np.load(HERE / "results" / "aux_labels.npz")["labels"]
    old_eval = pd.read_csv(ROOT / "strategy_ranked_mtf" / "results_micro" / "micro_candidate_events.csv")
    old_cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    old_labels, old_exits = old_cache["labels"], old_cache["exits"]
    cutoff = dev_end - (hold + 1) * 180_000
    aux_train = aux_events[(aux_events.signal_time >= start) & (aux_events.signal_time < cutoff)]
    old_train = old_eval[(old_eval.signal_time >= start) & (old_eval.signal_time < cutoff)]
    train = pd.concat([aux_train, old_train], ignore_index=True)
    train_y = np.concatenate([
        aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0,
        old_labels[old_train.index, config_index] > 0,
    ]).astype(np.int8)

    base.DATA = ROUND6
    fresh, data = base.build_dataset(symbols, test_start, test_end)
    fresh, labels, exits = base.label_all(fresh, data)
    fresh.reset_index(drop=True, inplace=True)
    fresh = add_mtf(fresh, ROUND6)
    fresh = add_rich(fresh, ROUND6)
    fresh = add_micro(fresh, ROUND6)
    fresh = add_time_features(fresh)
    scores = predict(train, fresh, train_y)
    base.TOP_PER_DAY = 50
    metric = base.select_and_measure(fresh, scores, labels[:, config_index], exits[:, config_index], test_start, test_end)
    output = {
        "status": "PASS", "model": "purged_cross_universe_rich_ranker",
        "config_index": config_index, "risk_pct": float(selection["risk_pct"]),
        "hold_3m_bars": hold, "purge_hours": (hold + 1) * 180_000 / 3_600_000,
        "auxiliary_symbols": int(aux_events.symbol.nunique()), "train_rows": len(train),
        "feature_count": len(FEATURES), "selection_source": "three purged development folds only",
        "metric": metric, "real_orders_allowed": False,
    }
    (RESULTS / "round6_aux_rich_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
