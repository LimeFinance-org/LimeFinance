#!/usr/bin/env python3
"""Frozen round-6 evaluation for the purged cross-universe ranker."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from compare_variants import add_time_features

from aux_ranker import FEATURES, STEP, load_or_build, predict


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
ROUND6 = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EXTENSION = ROOT / "strategy_ranked_research" / "results" / "round6_data_extension.json"
SELECTION = RESULTS / "aux_selection.json"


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
    aux_events, aux_labels, _, old_eval, old_labels, old_exits = load_or_build(audit)
    cutoff = dev_end - (hold + 1) * STEP
    aux_train = aux_events[(aux_events.signal_time >= start) & (aux_events.signal_time < cutoff)]
    eval_train = old_eval[(old_eval.signal_time >= start) & (old_eval.signal_time < cutoff)]
    train = pd.concat([aux_train, eval_train], ignore_index=True)
    train_y = np.concatenate([
        aux_labels[aux_train.index, config_index] > 0,
        old_labels[eval_train.index, config_index] > 0,
    ]).astype(np.int8)

    base.DATA = ROUND6
    fresh, data = base.build_dataset(symbols, test_start, test_end)
    fresh, labels, exits = base.label_all(fresh, data)
    fresh.reset_index(drop=True, inplace=True)
    fresh = add_time_features(fresh)
    scores = predict(train, fresh, train_y)
    base.TOP_PER_DAY = 50
    metric = base.select_and_measure(fresh, scores, labels[:, config_index], exits[:, config_index], test_start, test_end)
    output = {
        "status": "PASS", "model": "purged_cross_universe_ranker",
        "config_index": config_index, "risk_pct": float(selection["risk_pct"]),
        "hold_3m_bars": hold, "purge_hours": (hold + 1) * STEP / 3_600_000,
        "auxiliary_symbols": int(aux_events.symbol.nunique()), "train_rows": len(train),
        "selection_source": "three purged development folds only", "metric": metric,
        "real_orders_allowed": False,
    }
    (RESULTS / "round6_aux_oos.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
