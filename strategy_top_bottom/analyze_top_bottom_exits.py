#!/usr/bin/env python3
"""Frozen OOS exit comparison for predeclared top/bottom candidates."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

import top_bottom_research as research


HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
AUDIT = research.AUDIT
EVENTS = OUT / "candidate_events.csv"
LABELS = OUT / "labels_and_exits.npz"


def main() -> None:
    audit = pd.read_json(AUDIT, typ="series")
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = pd.read_csv(EVENTS)
    cache = np.load(LABELS)
    labels, exits = cache["labels"], cache["exits"]
    strategies = [
        "lagged|cross|w240|none|rsi_reclaim",
        "same_bar|cross|w60|ema15_strict|rsi_none",
        "same_bar|cross|w60|ema15_strict|rsi_reclaim",
        "lagged|cross|w120|none|rsi_reclaim",
        "same_bar|reclaim|w120|ema15_strict|rsi_reclaim",
    ]
    rows: list[dict[str, object]] = []
    for strategy_id in strategies:
        idx = events.index[events.strategy_id == strategy_id].to_numpy(np.int64)
        for config_index, config in enumerate(research.EXIT_CONFIGS):
            metric = research.metric_for_indices(events, labels, exits, idx, config_index, dev_end, study_end)
            rows.append({"strategy_id": strategy_id, "exit_config": config["name"], "config_index": config_index, **metric})
    pd.DataFrame(rows).to_csv(OUT / "oos_exit_comparison.csv", index=False)

    # Per-trade distribution for the selected development candidate's
    # no-price-stop result, to expose the small-win/large-loss asymmetry.
    selected = strategies[0]
    idx = events.index[(events.strategy_id == selected) & (events.signal_time >= dev_end) & (events.signal_time < study_end)].to_numpy(np.int64)
    values = labels[idx, 0]
    distribution = {
        "strategy_id": selected,
        "exit_config": research.EXIT_CONFIGS[0]["name"],
        "trades": int(np.isfinite(values).sum()),
        "min_trade_return_pct": float(np.nanmin(values) * 100.0),
        "p01_trade_return_pct": float(np.nanpercentile(values, 1) * 100.0),
        "median_trade_return_pct": float(np.nanmedian(values) * 100.0),
        "p99_trade_return_pct": float(np.nanpercentile(values, 99) * 100.0),
        "max_trade_return_pct": float(np.nanmax(values) * 100.0),
        "mean_winner_pct": float(values[values > 0].mean() * 100.0),
        "mean_loser_pct": float(values[values <= 0].mean() * 100.0),
        "loser_count": int((values <= 0).sum()),
    }
    (OUT / "selected_trade_distribution.json").write_text(__import__("json").dumps(distribution, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(pd.DataFrame(rows).to_string(index=False))
    print(distribution)


if __name__ == "__main__":
    main()
