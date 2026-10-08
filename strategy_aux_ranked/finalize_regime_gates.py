#!/usr/bin/env python3
"""Finish OOS evaluation from a completed regime-gate development table."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "strategy_ranked_research"))
sys.path.insert(0, str(HERE))
import ranked_research as rr  # noqa: E402
from compare_variants import add_time_features, predict_variant  # noqa: E402
from timestamp_rank_causal import select_timestamp  # noqa: E402


OUT = HERE / "results_regime_filters"
EVENTS = OUT / "events_with_filters.csv"
SUMMARY = OUT / "gate_development_summary.csv"
LABELS = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
STEP_MS = 180_000
CONFIG_INDEX = 7


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(EVENTS))
    events["pass_all"] = True
    cache = np.load(LABELS)
    original = events.original_event_row.to_numpy(np.int64)
    labels = cache["labels"][original]
    exits = cache["exits"][original]
    summary = pd.read_csv(SUMMARY)
    eligible = summary[summary.eligible_frequency.astype(bool)]
    pool = eligible if not eligible.empty else summary
    selected = pool.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "filter", "top_k_per_timestamp"],
        ascending=[False, False, False, True, True],
        kind="stable",
    ).iloc[0]
    selected_filter = str(selected["filter"])
    selected_top_k = int(selected["top_k_per_timestamp"])
    hold = rr.HOLDS[CONFIG_INDEX % len(rr.HOLDS)]
    purge_ms = (hold + 1) * STEP_MS
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end - purge_ms)].copy()
    y = (labels[train.index, CONFIG_INDEX] > 0).astype(np.int8)
    scores = predict_variant("separate_side", train, events, y, features)
    eligible_events = events[events[selected_filter].astype(bool)]
    oos = select_timestamp(
        eligible_events,
        scores,
        labels[:, CONFIG_INDEX],
        exits[:, CONFIG_INDEX],
        dev_end,
        study_end,
        selected_top_k,
        max_per_day=rr.TOP_PER_DAY,
    )
    result = {
        "status": "PASS",
        "config_index": CONFIG_INDEX,
        "risk_pct": rr.RISKS[CONFIG_INDEX // len(rr.HOLDS)] * 100,
        "hold_3m_bars": hold,
        "selected_filter": selected_filter,
        "top_k_per_timestamp": selected_top_k,
        "selection_rule": "completed gate_development_summary; three purged chronological development folds; current-timestamp ranking",
        "development_selected": selected.to_dict(),
        "frozen_oos": oos,
        "target_met": bool(oos.get("signals_min_day", 0) >= 50 and oos.get("win_rate_pct", 0.0) >= 70 and oos.get("net_sum_pct", 0.0) >= 100),
        "real_orders_allowed": False,
    }
    (OUT / "gate_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
