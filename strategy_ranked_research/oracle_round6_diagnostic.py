#!/usr/bin/env python3
"""Diagnostic upper bound only: future realized labels rank round-6 candidates.

This is intentionally not a strategy and must never be used for selection or
live orders.  It bounds what the current candidate pool and bracket exits can
achieve if the future outcome were known.
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

import ranked_research as rr


ROOT = rr.ROOT
ROUND6 = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EXTENSION = rr.RESULTS / "round6_data_extension.json"


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    start = int(extension["old_end_ms"])
    end = int(extension["new_end_ms"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    cache = rr.RESULTS / "round6_labels_and_exits.npz"
    events_path = rr.RESULTS / "round6_candidate_events.csv"
    rr.DATA = ROUND6
    if cache.exists() and events_path.exists():
        events = pd.read_csv(events_path)
        z = np.load(cache)
        labels, exits = z["labels"], z["exits"]
    else:
        events, data = rr.build_dataset(symbols, start, end)
        events, labels, exits = rr.label_all(events, data)
        events.reset_index(drop=True, inplace=True)
        events.to_csv(events_path, index=False)
        np.savez_compressed(cache, labels=labels, exits=exits)
    rr.TOP_PER_DAY = 50
    rows: list[dict[str, object]] = []
    for config_index, (risk, hold) in enumerate((r for r in [(x, y) for x in rr.RISKS for y in rr.HOLDS])):
        metric = rr.select_and_measure(events, labels[:, config_index], labels[:, config_index], exits[:, config_index], start, end)
        rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, **metric, "diagnostic_only": True})
    frame = pd.DataFrame(rows)
    frame.to_csv(rr.RESULTS / "round6_oracle_upper_bound.csv", index=False)
    print(frame.to_string(index=False))
    print(json.dumps({"status": "PASS", "diagnostic_only": True, "real_orders_allowed": False}, ensure_ascii=False))


if __name__ == "__main__":
    main()
