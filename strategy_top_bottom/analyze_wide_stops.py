#!/usr/bin/env python3
"""Evaluate wide catastrophic stops without re-running the full grid."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import top_bottom_research as research


HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
EVENTS_PATH = OUT / "candidate_events.csv"
AUDIT = research.AUDIT
STRATEGIES = (
    "lagged|cross|w240|none|rsi_reclaim",
    "same_bar|reclaim|w60|none|rsi_none",
    "same_bar|cross|w60|ema15_strict|rsi_none",
    "same_bar|cross|w60|ema15_strict|rsi_reclaim",
    "lagged|cross|w120|none|rsi_reclaim",
    "same_bar|reclaim|w120|ema15_strict|rsi_reclaim",
)
CONFIGS = (
    {"name": "mid_nostop_24h", "target": "mid", "stop": "none", "hold": 480},
    {"name": "mid_stop_8pct_24h", "target": "mid", "stop": "pct", "stop_pct": 0.08, "hold": 480},
    {"name": "mid_stop_10pct_24h", "target": "mid", "stop": "pct", "stop_pct": 0.10, "hold": 480},
    {"name": "mid_stop_15pct_48h", "target": "mid", "stop": "pct", "stop_pct": 0.15, "hold": 960},
)


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = pd.read_csv(EVENTS_PATH)
    chosen = events[events.strategy_id.isin(STRATEGIES)].copy()
    labels = np.full((len(events), len(CONFIGS)), np.nan, dtype=float)
    exits = np.full((len(events), len(CONFIGS)), -1, dtype=np.int64)
    for symbol, group in chosen.groupby("symbol", sort=False):
        _, arrays = research.prepare_symbol(symbol)
        positions = group.index.to_numpy(np.int64)
        for config_index, config in enumerate(CONFIGS):
            values, exit_idx = research.label_group(group, arrays, config)
            labels[positions, config_index] = values
            exits[positions, config_index] = exit_idx
        print(f"labeled {symbol}", flush=True)

    dev_span = dev_end - start_ms
    purge = (max(x["hold"] for x in CONFIGS) + 1) * research.STEP_MS
    folds = [
        (start_ms + dev_span * 2 // 10 + purge, start_ms + dev_span * 4 // 10),
        (start_ms + dev_span * 4 // 10 + purge, start_ms + dev_span * 6 // 10),
        (start_ms + dev_span * 6 // 10 + purge, start_ms + dev_span * 8 // 10),
    ]
    rows: list[dict[str, object]] = []
    for strategy_id in STRATEGIES:
        idx = events.index[events.strategy_id == strategy_id].to_numpy(np.int64)
        for config_index, config in enumerate(CONFIGS):
            for fold, (left, right) in enumerate(folds, start=1):
                rows.append({"split": "development", "fold": fold, "strategy_id": strategy_id, "exit_config": config["name"], "config_index": config_index, **research.metric_for_indices(events, labels, exits, idx, config_index, left, right)})
            rows.append({"split": "frozen_oos", "fold": 0, "strategy_id": strategy_id, "exit_config": config["name"], "config_index": config_index, **research.metric_for_indices(events, labels, exits, idx, config_index, dev_end, study_end)})
    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "wide_stop_comparison.csv", index=False)
    print(detail[detail.split == "frozen_oos"].to_string(index=False))


if __name__ == "__main__":
    main()
